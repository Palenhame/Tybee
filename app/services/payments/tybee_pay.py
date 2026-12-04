from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import aiohttp
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import session_factory
from app.db.models import Cover, Order, OrderStatus, RobokassaPayment, TybeePayLink, User
from app.services.payments.base import PaymentInstruction, PaymentProviderError, ProviderRuntimeConfig
from app.services.payments.config import load_provider_config
from app.services.payments.providers import tybee_pay_provider
from app.services.payments.settlement import finalize_order_payment, finalize_unban_payment
from app.services.support_transport import queue_support_message

logger = logging.getLogger(__name__)
_POLL_INTERVAL = timedelta(seconds=45)
_RETRY_INTERVAL = timedelta(minutes=2)


async def _lock_target(session: AsyncSession, target: Order | RobokassaPayment) -> Order | RobokassaPayment | None:
    if isinstance(target, RobokassaPayment):
        # Unban invoice creation locks the user before looking for the pending fine.
        await session.get(User, target.user_id, with_for_update=True, populate_existing=True)
    return await session.get(type(target), target.id, with_for_update=True, populate_existing=True)


def _is_payable(target: Order | RobokassaPayment) -> bool:
    if isinstance(target, Order):
        return target.status in (OrderStatus.AWAITING_PAYMENT.value, OrderStatus.PAYMENT_REVIEW.value)
    return target.status in ("pending", "review")


async def _lock_link_target(session: AsyncSession, link: TybeePayLink) -> Order | RobokassaPayment:
    if link.order_id is not None:
        target = await session.get(Order, link.order_id)
    else:
        target = await session.get(RobokassaPayment, link.unban_payment_id)
    if target is not None:
        target = await _lock_target(session, target)
    if target is None:
        raise PaymentProviderError("Tybee Pay: платёжный счёт не найден")
    await session.refresh(link, with_for_update=True)
    return target


async def _settle(
    session: AsyncSession, link: TybeePayLink, target: Order | RobokassaPayment, amount: Decimal,
) -> bool:
    if amount * 100 != link.amount_kop:
        return False
    if link.status == "paid":
        return True

    if isinstance(target, Order):
        result = await finalize_order_payment(session, target.id, amount, provider="tybee_pay", external_id=link.code)
        recorded_code = target.external_payment_id if target.payment_provider == "tybee_pay" else None
    else:
        result = await finalize_unban_payment(session, target.id, amount, provider="tybee_pay", external_id=link.code)
        recorded_code = target.external_id if target.provider == "tybee_pay" else None
    if result.status not in ("paid", "already_paid", "paid_after_cancel"):
        return False

    if result.status == "already_paid" and recorded_code != link.code:
        user = await session.get(User, target.user_id)
        if user is not None:
            is_order = isinstance(target, Order)
            invoice = f"заказу #{target.id}" if is_order else f"штрафу #{target.id}"
            await queue_support_message(
                session, user,
                f"Повторная оплата по {invoice} через Tybee Pay — {amount} ₽, ссылка {link.code}. Проверьте возврат.",
                kind="payment_after_cancel", order_id=target.id if is_order else None,
                external_id=f"tybee-pay-duplicate:{link.code}",
                cover=await session.get(Cover, target.cover_id) if target.cover_id else None,
            )
    link.status = "paid"
    return True


async def prepare_tybee_pay(
    session: AsyncSession, target: Order | RobokassaPayment, config: ProviderRuntimeConfig,
    http_session: aiohttp.ClientSession | None = None,
) -> PaymentInstruction | None:
    """Prepare the link for an order already locked by the gateway or a pending fine."""
    if isinstance(target, RobokassaPayment):
        target = await _lock_target(session, target)
    if target is None or not _is_payable(target):
        return None
    is_order = isinstance(target, Order)
    target_column = TybeePayLink.order_id if is_order else TybeePayLink.unban_payment_id
    link = await session.scalar(select(TybeePayLink).where(target_column == target.id))
    amount = target.price if is_order else target.amount
    if link is None:
        if amount is None:
            return None
        remote = await tybee_pay_provider.create_link(
            invoice_id=target.id, amount=amount, kind="order" if is_order else "unban",
            config=config, http_session=http_session,
        )
        link = TybeePayLink(
            code=remote.code, order_id=target.id if is_order else None,
            unban_payment_id=None if is_order else target.id, url=remote.url,
            amount_kop=remote.amount_kop, status="active",
            next_check_at=datetime.now(timezone.utc) + _POLL_INTERVAL,
        )
        session.add(link)
        if remote.status == "paid":
            if not await _settle(session, link, target, Decimal(remote.amount_kop) / 100):
                raise PaymentProviderError("Tybee Pay: не удалось подтвердить оплату найденной ссылки")
        elif remote.status == "canceled":
            link.status = "canceled"
    if link.status != "active" or amount is None or link.amount_kop != amount * 100:
        return None

    if is_order:
        target.payment_provider = "tybee_pay"
        target.external_payment_id = link.code
    else:
        target.provider = "tybee_pay"
        target.external_id = link.code
    if target.payment_url != link.url:
        target.payment_url = link.url
        target.payment_url_created_at = datetime.now(timezone.utc)
    await session.flush()
    return PaymentInstruction(provider="tybee_pay", mode="redirect", url=link.url, external_id=link.code)


async def settle_tybee_webhook(
    session: AsyncSession, code: str, amount: Decimal, reference: str | None = None,
) -> bool | None:
    link = await session.get(TybeePayLink, code)
    if link is not None:
        target = await _lock_link_target(session, link)
        return await _settle(session, link, target, amount)

    # A customer may have received the URL just before the local commit failed.
    # Recover only a code we could have issued for the signed invoice reference.
    recovered = tybee_pay_provider.recover_target(code, reference) if reference else None
    if recovered is None:
        return None
    kind, target_id = recovered
    model = Order if kind == "order" else RobokassaPayment
    target = await session.get(model, target_id)
    if target is not None:
        target = await _lock_target(session, target)
    if target is None:
        return None
    is_order = isinstance(target, Order)
    target_column = TybeePayLink.order_id if is_order else TybeePayLink.unban_payment_id
    link = await session.scalar(select(TybeePayLink).where(target_column == target.id).with_for_update())
    if link is not None:
        return link.code == code and await _settle(session, link, target, amount)
    if amount != (target.price if is_order else target.amount):
        return False
    link = TybeePayLink(
        code=code, order_id=target.id if is_order else None,
        unban_payment_id=None if is_order else target.id,
        url=f"https://tybee.ru/paylink/{code}", amount_kop=int(amount * 100), status="active",
    )
    session.add(link)
    return await _settle(session, link, target, amount)


async def _reconcile(
    session: AsyncSession, link: TybeePayLink, config: ProviderRuntimeConfig,
    http_session: aiohttp.ClientSession | None = None,
) -> str:
    target = await _lock_link_target(session, link)
    if link.status != "active":
        return link.status
    if not tybee_pay_provider.is_configured(config.public, config.secrets):
        raise PaymentProviderError("Tybee Pay: провайдер не настроен")

    remote = await tybee_pay_provider.get_link(link.code, config, http_session)
    if remote is None:
        # A configured key may have been replaced. Do not discard a previously issued link.
        raise PaymentProviderError("Tybee Pay: ранее выданная ссылка недоступна")
    if remote.amount_kop != link.amount_kop:
        raise PaymentProviderError("Tybee Pay: сумма ссылки отличается от суммы счёта")
    if remote.status == "active" and not _is_payable(target):
        remote = await tybee_pay_provider.cancel_link(link.code, config, http_session)

    if remote is None:
        raise PaymentProviderError("Tybee Pay: отмену ссылки не удалось проверить")
    if remote.status == "paid":
        if not await _settle(session, link, target, Decimal(remote.amount_kop) / 100):
            raise PaymentProviderError("Tybee Pay: не удалось подтвердить оплату найденной ссылки")
    elif remote.status == "canceled":
        link.status = "canceled"
        if _is_payable(target) and target.payment_url == link.url:
            target.payment_url = target.payment_url_created_at = None
            if isinstance(target, Order):
                target.payment_provider = target.external_payment_id = None
            else:
                target.provider, target.external_id = "robokassa", None
    link.next_check_at = datetime.now(timezone.utc) + _POLL_INTERVAL
    return link.status


async def check_tybee_payment(
    session: AsyncSession, target: Order | RobokassaPayment,
    http_session: aiohttp.ClientSession | None = None,
) -> str:
    target_column = TybeePayLink.order_id if isinstance(target, Order) else TybeePayLink.unban_payment_id
    link = await session.scalar(select(TybeePayLink).where(target_column == target.id))
    if link is None:
        return "not_found"
    config = await load_provider_config(session, "tybee_pay")
    return await _reconcile(session, link, config, http_session)


async def schedule_tybee_cancel(session: AsyncSession, order_id: int) -> None:
    await session.execute(
        update(TybeePayLink).where(TybeePayLink.order_id == order_id, TybeePayLink.status == "active")
        .values(next_check_at=func.now())
    )


async def reconcile_due_tybee_links() -> None:
    async with session_factory() as session:
        codes = list(await session.scalars(
            select(TybeePayLink.code)
            .where(TybeePayLink.status == "active", TybeePayLink.next_check_at <= func.now())
            .order_by(TybeePayLink.next_check_at, TybeePayLink.code).limit(20)
        ))
    if not codes:
        return
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as http:
        for code in codes:
            try:
                async with session_factory() as session:
                    link = await session.get(TybeePayLink, code)
                    if link is None:
                        continue
                    config = await load_provider_config(session, "tybee_pay")
                    await _reconcile(session, link, config, http)
                    await session.commit()
            except PaymentProviderError as exc:
                logger.warning("Could not reconcile Tybee Pay link %s: %s", code, exc)
                async with session_factory() as session:
                    await session.execute(
                        update(TybeePayLink).where(TybeePayLink.code == code, TybeePayLink.status == "active")
                        .values(next_check_at=datetime.now(timezone.utc) + _RETRY_INTERVAL)
                    )
                    await session.commit()


async def tybee_pay_worker() -> None:
    while True:
        try:
            await reconcile_due_tybee_links()
        except Exception:
            logger.exception("Tybee Pay reconciliation failed")
        await asyncio.sleep(5)

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from random import uniform

import aiohttp
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import session_factory
from app.db.models import Order, OrderStatus, RobokassaPayment, TybeePayLink, User
from app.services.payments.base import PaymentInstruction, PaymentProviderError, ProviderRuntimeConfig
from app.services.payments.config import load_provider_config
from app.services.payments.providers import tybee_pay_provider
from app.services.payments.providers.tybee_pay import Paylink
from app.services.payments.settlement import finalize_order_payment, finalize_unban_payment, remember_payment_reference

logger = logging.getLogger(__name__)
_POLL_INTERVAL = timedelta(seconds=45)
_RETRY_INTERVAL = timedelta(minutes=2)
_CLAIM_INTERVAL = timedelta(minutes=3)
_WORKERS = 5
_BATCH_SIZE = 20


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
    target = await _get_link_target(session, link)
    target = await _lock_target(session, target)
    if target is None:
        raise PaymentProviderError("Tybee Pay: платёжный счёт не найден")
    await session.refresh(link, with_for_update=True)
    return target


async def _get_link_target(session: AsyncSession, link: TybeePayLink) -> Order | RobokassaPayment:
    if link.order_id is not None:
        target = await session.get(Order, link.order_id)
    else:
        target = await session.get(RobokassaPayment, link.unban_payment_id)
    if target is None:
        raise PaymentProviderError("Tybee Pay: платёжный счёт не найден")
    return target


async def _latest_link(session: AsyncSession, target: Order | RobokassaPayment) -> TybeePayLink | None:
    target_column = TybeePayLink.order_id if isinstance(target, Order) else TybeePayLink.unban_payment_id
    return await session.scalar(
        select(TybeePayLink).where(target_column == target.id).order_by(TybeePayLink.attempt.desc()).limit(1)
    )


async def _settle(
    session: AsyncSession, link: TybeePayLink, target: Order | RobokassaPayment, amount: Decimal,
) -> bool:
    if amount * 100 != link.amount_kop:
        return False
    if link.status == "paid":
        return True

    if isinstance(target, Order):
        result = await finalize_order_payment(session, target.id, amount, provider="tybee_pay", external_id=link.code)
    else:
        result = await finalize_unban_payment(session, target.id, amount, provider="tybee_pay", external_id=link.code)
    if result.status not in ("paid", "already_paid", "paid_after_cancel"):
        return False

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
    link = await _latest_link(session, target)
    amount = target.price if is_order else target.amount
    if link is None or link.status == "canceled":
        if amount is None:
            return None
        attempt = 1 if link is None else link.attempt + 1
        try:
            async with asyncio.timeout(12):
                remote = await tybee_pay_provider.create_link(
                    invoice_id=target.id, amount=amount, kind="order" if is_order else "unban",
                    config=config, http_session=http_session, attempt=attempt,
                )
        except TimeoutError as exc:
            raise PaymentProviderError("Tybee Pay: превышено время выставления счёта") from exc
        link = TybeePayLink(
            code=remote.code, order_id=target.id if is_order else None,
            unban_payment_id=None if is_order else target.id, url=remote.url,
            amount_kop=remote.amount_kop, status="active", attempt=attempt,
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

    await remember_payment_reference(session, target)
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
    kind, target_id, attempt = recovered
    model = Order if kind == "order" else RobokassaPayment
    target = await session.get(model, target_id)
    if target is not None:
        target = await _lock_target(session, target)
    if target is None:
        return None
    is_order = isinstance(target, Order)
    link = await session.get(TybeePayLink, code, with_for_update=True)
    if link is not None:
        return await _settle(session, link, target, amount)
    latest = await _latest_link(session, target)
    if attempt != (1 if latest is None else latest.attempt + 1):
        return False
    if amount != (target.price if is_order else target.amount):
        return False
    link = TybeePayLink(
        code=code, order_id=target.id if is_order else None,
        unban_payment_id=None if is_order else target.id,
        url=f"https://tybee.ru/paylink/{code}", amount_kop=int(amount * 100), status="active", attempt=attempt,
    )
    session.add(link)
    return await _settle(session, link, target, amount)


async def _fetch_remote_status(
    code: str, amount_kop: int, *, cancel: bool, config: ProviderRuntimeConfig,
    http_session: aiohttp.ClientSession | None = None,
) -> Paylink:
    if not tybee_pay_provider.is_configured(config.public, config.secrets):
        raise PaymentProviderError("Tybee Pay: провайдер не настроен")

    remote = await tybee_pay_provider.get_link(code, config, http_session)
    if remote is None:
        # A configured key may have been replaced. Do not discard a previously issued link.
        raise PaymentProviderError("Tybee Pay: ранее выданная ссылка недоступна")
    if remote.amount_kop != amount_kop:
        raise PaymentProviderError("Tybee Pay: сумма ссылки отличается от суммы счёта")
    if remote.status == "active" and cancel:
        remote = await tybee_pay_provider.cancel_link(code, config, http_session)

    if remote is None:
        raise PaymentProviderError("Tybee Pay: отмену ссылки не удалось проверить")
    if remote.amount_kop != amount_kop:
        raise PaymentProviderError("Tybee Pay: сумма ссылки отличается от суммы счёта")
    return remote


async def _apply_remote_status(session: AsyncSession, link: TybeePayLink, remote: Paylink) -> str:
    target = await _lock_link_target(session, link)
    # A webhook may have committed while the HTTP request was in progress.
    if link.status == "paid" or (link.status == "canceled" and remote.status != "paid"):
        return link.status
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
    interval = _POLL_INTERVAL if _is_payable(target) else timedelta(0)
    link.check_failures = 0
    link.next_check_at = datetime.now(timezone.utc) + interval
    return link.status


async def check_tybee_payment(
    session: AsyncSession, target: Order | RobokassaPayment,
    http_session: aiohttp.ClientSession | None = None,
) -> str:
    link = await _latest_link(session, target)
    if link is None:
        return "not_found"
    if link.status != "active":
        return link.status
    config = await load_provider_config(session, "tybee_pay")
    remote = await _fetch_remote_status(
        link.code, link.amount_kop, cancel=not _is_payable(target), config=config, http_session=http_session,
    )
    return await _apply_remote_status(session, link, remote)


async def schedule_tybee_cancel(session: AsyncSession, order_id: int) -> None:
    await session.execute(
        update(TybeePayLink).where(TybeePayLink.order_id == order_id, TybeePayLink.status == "active")
        .values(next_check_at=func.now())
    )


async def _claim_due_links() -> list[str]:
    async with session_factory() as session:
        links = list(await session.scalars(
            select(TybeePayLink)
            .where(TybeePayLink.status == "active", TybeePayLink.next_check_at <= func.now())
            .order_by(TybeePayLink.next_check_at, TybeePayLink.code)
            .limit(_BATCH_SIZE).with_for_update(skip_locked=True)
        ))
        if not links:
            return []
        now = datetime.now(timezone.utc)
        oldest_due = links[0].next_check_at
        if oldest_due.tzinfo is None:
            oldest_due = oldest_due.replace(tzinfo=timezone.utc)
        if now - oldest_due > _RETRY_INTERVAL:
            logger.warning("Tybee Pay reconciliation is %.0f seconds behind", (now - oldest_due).total_seconds())
        for link in links:
            link.next_check_at = now + _CLAIM_INTERVAL
        codes = [link.code for link in links]
        await session.commit()
        return codes


async def _reconcile_claimed_link(code: str, http: aiohttp.ClientSession) -> None:
    try:
        async with session_factory() as session:
            link = await session.get(TybeePayLink, code)
            if link is None or link.status != "active":
                return
            amount = link.amount_kop
            cancel = not _is_payable(await _get_link_target(session, link))
            config = await load_provider_config(session, "tybee_pay")

        remote = await _fetch_remote_status(code, amount, cancel=cancel, config=config, http_session=http)

        async with session_factory() as session:
            link = await session.get(TybeePayLink, code)
            if link is not None:
                await _apply_remote_status(session, link, remote)
                await session.commit()
    except PaymentProviderError as exc:
        logger.warning("Could not reconcile Tybee Pay link %s: %s", code, exc)
        async with session_factory() as session:
            link = await session.get(TybeePayLink, code, with_for_update=True)
            if link is not None and link.status == "active":
                link.check_failures = min(link.check_failures + 1, 4)
                delay = _RETRY_INTERVAL * (2 ** (link.check_failures - 1))
                link.next_check_at = datetime.now(timezone.utc) + delay + timedelta(seconds=uniform(0, 15))
                await session.commit()


async def reconcile_due_tybee_links() -> None:
    codes = await _claim_due_links()
    if not codes:
        return
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as http:
        for offset in range(0, len(codes), _WORKERS):
            results = await asyncio.gather(
                *(_reconcile_claimed_link(code, http) for code in codes[offset:offset + _WORKERS]),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    logger.error("Tybee Pay reconciliation failed", exc_info=result)


async def tybee_pay_worker() -> None:
    while True:
        try:
            await reconcile_due_tybee_links()
        except Exception:
            logger.exception("Tybee Pay reconciliation failed")
        await asyncio.sleep(5)

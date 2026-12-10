from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from typing import Literal

from sqlalchemy import case, func, literal, select, union
from sqlalchemy.ext.asyncio import AsyncSession

from app import texts
from app.db.models import (
    Cover,
    Order,
    OrderStatus,
    PaymentReference,
    RobokassaPayment,
    SupportOutbox,
    SupportThread,
    User,
)
from app.services.payments.base import PROVIDER_LABELS, PaymentTargetKind, WebhookEvent
from app.services.support_transport import queue_support_message
from app.support.common import DELIVERY

_FULFILLMENT = frozenset(DELIVERY)
_REFUNDS = frozenset({OrderStatus.REFUND_PENDING.value, OrderStatus.REFUNDED.value})


@dataclass(frozen=True)
class SettlementResult:
    status: Literal[
        "paid",
        "already_paid",
        "paid_after_cancel",
        "not_found",
        "amount_mismatch",
        "invalid_state",
    ]
    order: Order | None = None
    unban_payment: RobokassaPayment | None = None


def _support_external_id(provider: str, order_id: int) -> str:
    if provider == "robokassa":
        return f"robokassa:{order_id}"
    return f"payment:{provider}:{order_id}"


async def remember_payment_reference(session: AsyncSession, target: Order | RobokassaPayment) -> None:
    is_order = isinstance(target, Order)
    provider = target.payment_provider if is_order else target.provider
    external_id = target.external_payment_id if is_order else target.external_id
    if not provider or provider == "tybee_pay" or not external_id:
        return
    if await session.get(PaymentReference, (provider, external_id)) is None:
        session.add(PaymentReference(
            provider=provider, external_id=external_id,
            order_id=target.id if is_order else None,
            unban_payment_id=None if is_order else target.id,
        ))


async def _record_duplicate_payment(
    session: AsyncSession, target: Order | RobokassaPayment,
    provider: str, external_id: str | None, amount: Decimal,
) -> None:
    is_order = isinstance(target, Order)
    recorded_provider = target.payment_provider if is_order else target.provider
    recorded_id = target.external_payment_id if is_order else target.external_id
    if provider == "manual" or (recorded_provider is None and provider != "tybee_pay"):
        return
    if provider == recorded_provider and (provider == "robokassa" or external_id == recorded_id):
        return
    user = await session.get(User, target.user_id)
    if user is None:
        return
    kind = "order" if is_order else "unban"
    reference = sha256(f"{provider}:{kind}:{target.id}:{external_id or ''}".encode()).hexdigest()
    invoice = f"заказу #{target.id}" if is_order else f"штрафу #{target.id}"
    label = PROVIDER_LABELS.get(provider, provider)
    payment_detail = f" Идентификатор платежа {external_id}." if external_id else ""
    await queue_support_message(
        session, user, f"Повторная оплата по {invoice} через {label} — {amount} ₽.{payment_detail} Проверьте возврат.",
        kind="payment_after_cancel", order_id=target.id if is_order else None,
        external_id=f"duplicate-payment:{reference}",
        cover=await session.get(Cover, target.cover_id) if target.cover_id else None,
    )


async def handle_paid_after_cancel(
    session: AsyncSession,
    order: Order,
    *,
    provider: str,
    external_id: str | None = None,
) -> None:
    """Money arrived for a cancelled or rejected order: move it to refund_pending and notify support."""
    was_rejected = order.status == OrderStatus.REJECTED.value
    user = await session.get(User, order.user_id)
    await remember_payment_reference(session, order)
    order.status = OrderStatus.REFUND_PENDING.value
    order.paid_at = datetime.now(timezone.utc)
    order.paid_amount = order.price
    order.payment_provider = provider
    order.external_payment_id = external_id
    order.paid_staff_id = await session.scalar(
        select(SupportThread.assigned_to).where(SupportThread.user_id == order.user_id)
    )
    session.add(
        SupportOutbox(
            user_id=order.user_id,
            order_id=order.id,
            kind="status:refund_pending",
            body=f"📦 Заказ #{order.id}: новый статус — <b>{texts.STATUS_LABELS['refund_pending']}</b>",
            cover_id=order.cover_id,
        )
    )
    if user is not None:
        reason_adj = "отклонённому" if was_rejected else "отменённому"
        await queue_support_message(
            session,
            user,
            f"Оплата по {reason_adj} заказу #{order.id} — нужен возврат ({order.price} ₽)",
            kind="payment_after_cancel",
            order_id=order.id,
            external_id=_support_external_id(provider, order.id),
            cover=await session.get(Cover, order.cover_id) if order.cover_id else None,
        )
    await session.flush()


async def finalize_order_payment(
    session: AsyncSession,
    order_id: int,
    amount: Decimal,
    *,
    provider: str,
    external_id: str | None = None,
    approved_by: int | None = None,
) -> SettlementResult:
    """Atomically settle an order payment within the caller's transaction (no commit)."""
    order = await session.scalar(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None:
        return SettlementResult(status="not_found")
    if order.price is None or amount != Decimal(order.price):
        return SettlementResult(status="amount_mismatch", order=order)
    if order.status == OrderStatus.APPROVED.value or order.status in _FULFILLMENT:
        await _record_duplicate_payment(session, order, provider, external_id, amount)
        return SettlementResult(status="already_paid", order=order)
    if order.status in _REFUNDS and order.paid_at is not None:
        await _record_duplicate_payment(session, order, provider, external_id, amount)
        return SettlementResult(status="already_paid", order=order)
    if order.status in {OrderStatus.CANCELLED.value, OrderStatus.REJECTED.value}:
        await handle_paid_after_cancel(
            session,
            order,
            provider=provider,
            external_id=external_id,
        )
        return SettlementResult(status="paid_after_cancel", order=order)
    if order.status not in {OrderStatus.AWAITING_PAYMENT.value, OrderStatus.PAYMENT_REVIEW.value}:
        return SettlementResult(status="invalid_state", order=order)

    user = await session.get(User, order.user_id)
    if user is None:
        return SettlementResult(status="not_found", order=order)

    await remember_payment_reference(session, order)
    order.status = OrderStatus.APPROVED.value
    order.paid_at = datetime.now(timezone.utc)
    order.paid_amount = order.price
    order.payment_provider = provider
    order.external_payment_id = external_id
    if approved_by is not None:
        order.payment_approved_by = approved_by
    order.paid_staff_id = await session.scalar(
        select(SupportThread.assigned_to).where(SupportThread.user_id == order.user_id)
    )

    from app.finance import payroll

    await payroll.credit_order_paid(session, order)

    provider_label = PROVIDER_LABELS.get(provider, provider)
    if provider == "manual":
        approval_body = f"Оплата по заказу #{order.id} подтверждена вручную"
        support_body = f"Оплата по заказу #{order.id} на сумму {order.price} ₽ подтверждена сотрудником"
    else:
        approval_body = f"Оплата {provider_label} по заказу #{order.id} подтверждена"
        support_body = f"{provider_label} подтвердила оплату по заказу #{order.id} на сумму {order.price} ₽"

    session.add(
        SupportOutbox(
            user_id=order.user_id,
            order_id=order.id,
            kind="approval",
            body=approval_body,
            cover_id=order.cover_id,
        )
    )
    await queue_support_message(
        session,
        user,
        support_body,
        kind="payment_success",
        order_id=order.id,
        external_id=_support_external_id(provider, order.id),
        cover=await session.get(Cover, order.cover_id) if order.cover_id else None,
    )
    await session.flush()
    return SettlementResult(status="paid", order=order)


async def finalize_unban_payment(
    session: AsyncSession,
    payment_id: int,
    amount: Decimal,
    *,
    provider: str,
    external_id: str | None = None,
    approved_by: int | None = None,
) -> SettlementResult:
    """Atomically settle an unban fine payment within the caller's transaction (no commit)."""
    payment = await session.scalar(
        select(RobokassaPayment)
        .where(RobokassaPayment.id == payment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if payment is None:
        return SettlementResult(status="not_found")
    if amount != Decimal(payment.amount):
        return SettlementResult(status="amount_mismatch", unban_payment=payment)
    if payment.status == "paid":
        await _record_duplicate_payment(session, payment, provider, external_id, amount)
        return SettlementResult(status="already_paid", unban_payment=payment)
    if payment.status not in {"pending", "review"}:
        return SettlementResult(status="invalid_state", unban_payment=payment)

    user = await session.get(User, payment.user_id)
    if user is None:
        return SettlementResult(status="not_found", unban_payment=payment)

    await remember_payment_reference(session, payment)
    payment.status = "paid"
    payment.processed_at = datetime.now(timezone.utc)
    payment.provider = provider
    payment.external_id = external_id
    if approved_by is not None:
        payment.approved_by = approved_by
    user.is_banned = False
    session.add(
        SupportOutbox(
            user_id=user.id,
            order_id=None,
            kind="unbanned",
            body=texts.UNBANNED,
            cover_id=payment.cover_id,
        )
    )
    await session.flush()
    return SettlementResult(status="paid", unban_payment=payment)


async def resolve_target_by_external_id(
    session: AsyncSession,
    provider: str,
    external_id: str,
) -> tuple[PaymentTargetKind | None, int | None]:
    """Resolve a unique target across active and previous provider invoices."""
    if not external_id:
        return (None, None)

    targets = union(
        select(literal("order").label("kind"), Order.id.label("id")).where(
            Order.payment_provider == provider,
            Order.external_payment_id == external_id,
        ),
        select(literal("unban"), RobokassaPayment.id).where(
            RobokassaPayment.provider == provider,
            RobokassaPayment.external_id == external_id,
        ),
        select(
            case((PaymentReference.order_id.is_not(None), "order"), else_="unban"),
            func.coalesce(PaymentReference.order_id, PaymentReference.unban_payment_id),
        ).where(PaymentReference.provider == provider, PaymentReference.external_id == external_id),
    ).subquery()
    matches = (await session.execute(select(targets).limit(2))).all()
    if len(matches) == 1:
        kind, target_id = matches[0]
        return kind, target_id
    return None, None


async def resolve_robokassa_target(
    session: AsyncSession, event: WebhookEvent,
) -> PaymentTargetKind | None:
    if event.target_kind is not None:
        return event.target_kind

    # Legacy links signed only InvId. Accept them when it identifies a single record.
    candidates = select(
        select(Order.id).where(Order.id == event.target_id).exists(),
        select(RobokassaPayment.id).where(RobokassaPayment.id == event.target_id).exists(),
    )
    order_exists, unban_exists = (await session.execute(candidates)).one()
    if order_exists == unban_exists:
        return None
    return "order" if order_exists else "unban"

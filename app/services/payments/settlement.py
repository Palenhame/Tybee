from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import texts
from app.db.models import (
    Cover,
    Order,
    OrderStatus,
    RobokassaPayment,
    SupportOutbox,
    SupportThread,
    User,
)
from app.services.payments.base import PROVIDER_LABELS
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
    order.status = OrderStatus.REFUND_PENDING.value
    order.paid_at = datetime.now(timezone.utc)
    order.paid_amount = order.price
    order.payment_provider = provider
    if external_id is not None:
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
        return SettlementResult(status="already_paid", order=order)
    if order.status in _REFUNDS and order.paid_at is not None:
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

    order.status = OrderStatus.APPROVED.value
    order.paid_at = datetime.now(timezone.utc)
    order.paid_amount = order.price
    order.payment_provider = provider
    if external_id is not None:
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
        return SettlementResult(status="already_paid", unban_payment=payment)
    if payment.status not in {"pending", "review"}:
        return SettlementResult(status="invalid_state", unban_payment=payment)

    user = await session.get(User, payment.user_id)
    if user is None:
        return SettlementResult(status="not_found", unban_payment=payment)

    payment.status = "paid"
    payment.processed_at = datetime.now(timezone.utc)
    payment.provider = provider
    if external_id is not None:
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
) -> tuple[Literal["order", "unban"] | None, int | None]:
    """Resolve whether an external payment ID belongs to an order or an unban invoice."""
    if not external_id:
        return (None, None)

    order_id = await session.scalar(
        select(Order.id)
        .where(
            Order.payment_provider == provider,
            Order.external_payment_id == external_id,
        )
        .limit(1)
    )
    if order_id is not None:
        return ("order", int(order_id))

    unban_id = await session.scalar(
        select(RobokassaPayment.id)
        .where(
            RobokassaPayment.provider == provider,
            RobokassaPayment.external_id == external_id,
        )
        .limit(1)
    )
    if unban_id is not None:
        return ("unban", int(unban_id))

    return (None, None)

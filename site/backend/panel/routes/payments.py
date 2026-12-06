from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Cover,
    Order,
    OrderStatus,
    RobokassaPayment,
    Staff,
    SupportAttachment,
    SupportOutbox,
    SupportThread,
    SupportThreadMessage,
    User,
)
from app.services import secret_box
from app.services.payments import (
    PROVIDER_LABELS,
    PROVIDER_NAMES,
    PaymentConfigError,
    PaymentProvider,
    ProviderRuntimeConfig,
    finalize_order_payment,
    finalize_unban_payment,
    get_active_provider_name,
    load_provider_config,
    save_provider_config,
    set_active_provider,
)
from app.services.payments.settlement import _FULFILLMENT, _REFUNDS
from app.services.secret_box import SecretBoxError
from panel import support_events
from panel.audit import write_audit
from panel.auth import csrf_guard, require_perm
from panel.deps import get_session
from panel.permissions import Perm
from panel.routes.support import proof_attachment_json, serve_attachment

router = APIRouter(prefix="/api/payments", tags=["payments"], dependencies=[Depends(csrf_guard)])
manage = require_perm(Perm.PAYMENTS_MANAGE)
approve = require_perm(Perm.PAYMENTS_APPROVE)


def _iso(value: datetime | None) -> str | None:
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat() if value else None


async def _clear_review_needs_reply(session: AsyncSession, thread: SupportThread) -> None:
    last_staff_id = await session.scalar(
        select(func.max(SupportThreadMessage.id)).where(
            SupportThreadMessage.thread_id == thread.id,
            SupportThreadMessage.direction == "staff",
        )
    )
    client_q = select(SupportThreadMessage.id).where(
        SupportThreadMessage.thread_id == thread.id,
        SupportThreadMessage.direction == "client",
    )
    if last_staff_id is not None:
        client_q = client_q.where(SupportThreadMessage.id > last_staff_id)
    has_unanswered_client = await session.scalar(client_q.limit(1)) is not None
    if not has_unanswered_client:
        thread.needs_reply = False
        thread.waiting_since = None


async def _record_manual_thread_event(
    session: AsyncSession,
    user_id: int,
    staff: Staff,
    *,
    kind: str | None,
    body: str | None,
    order_id: int | None = None,
) -> None:
    thread = await session.scalar(
        select(SupportThread).where(SupportThread.user_id == user_id).with_for_update()
    )
    if thread is None:
        return
    if kind and body:
        session.add(
            SupportThreadMessage(
                thread_id=thread.id,
                direction="system",
                kind=kind,
                staff_id=staff.telegram_id,
                body=body,
                order_id=order_id,
            )
        )
        thread.last_message_at = datetime.now(timezone.utc)
    await _clear_review_needs_reply(session, thread)


def _provider_payload(
    name: str,
    cfg: ProviderRuntimeConfig,
    adapter: PaymentProvider,
) -> dict[str, Any]:
    return {
        "provider": name,
        "label": PROVIDER_LABELS[name],
        "configured": adapter.is_configured(cfg.public, cfg.secrets),
        "enabled": cfg.enabled,
        "public_config": cfg.public,
        "secrets_set": {field: bool(cfg.secrets.get(field)) for field in adapter.secret_fields},
        "secret_fields": list(adapter.secret_fields),
        "updated_at": _iso(cfg.updated_at),
        "webhook_path": f"/payments/{name}/webhook" if name != "manual" else None,
    }


@router.get("/settings")
async def get_payment_settings(
    _: Staff = Depends(manage),
    session: AsyncSession = Depends(get_session),
):
    from app.services.payments.providers import get_provider

    active_provider = await get_active_provider_name(session)
    providers: dict[str, Any] = {}
    for name in PROVIDER_NAMES:
        adapter = get_provider(name)
        cfg = await load_provider_config(session, name)
        providers[name] = _provider_payload(name, cfg, adapter)
    return {
        "active_provider": active_provider,
        "encryption_configured": secret_box.key_configured(),
        "providers": providers,
    }


class ActiveProviderBody(BaseModel):
    provider: str = Field(min_length=1, max_length=24)


@router.put("/active")
async def update_active_provider(
    body: ActiveProviderBody,
    me: Staff = Depends(manage),
    session: AsyncSession = Depends(get_session),
):
    try:
        row = await set_active_provider(session, body.provider, actor_id=me.telegram_id)
    except PaymentConfigError as exc:
        msg = str(exc)
        if msg.startswith("Unknown payment provider"):
            msg = f"Неизвестный платёжный провайдер: {body.provider}"
        raise HTTPException(422, msg) from None

    active_provider = row.active_provider
    updated_at = _iso(row.updated_at)
    await write_audit(session, me, "payments.active", body.provider, {"provider": body.provider})
    await session.commit()
    return {
        "active_provider": active_provider,
        "updated_at": updated_at,
    }


class ProviderUpdateBody(BaseModel):
    public_config: dict[str, Any] = Field(default_factory=dict)
    secrets: dict[str, str] = Field(default_factory=dict)


@router.put("/providers/{name}")
async def update_provider_config(
    name: str,
    body: ProviderUpdateBody,
    me: Staff = Depends(manage),
    session: AsyncSession = Depends(get_session),
):
    if name not in PROVIDER_NAMES:
        raise HTTPException(404, "Платёжный провайдер не найден")

    from app.services.payments.providers import get_provider

    adapter = get_provider(name)
    if adapter.secret_fields and not secret_box.key_configured():
        raise HTTPException(
            503,
            "WEB_SESSION_SECRET не задан. Укажите одинаковый секрет для процессов bot и site.",
        )

    try:
        row = await save_provider_config(
            session,
            name,
            public_config=body.public_config,
            secrets_update=body.secrets,
            actor_id=me.telegram_id,
        )
    except SecretBoxError:
        raise HTTPException(
            409,
            "Сохранённые секреты нельзя расшифровать. Введите секреты заново.",
        ) from None
    except PaymentConfigError as exc:
        raise HTTPException(422, str(exc)) from None

    await write_audit(
        session,
        me,
        "payments.provider.update",
        name,
        {
            "provider": name,
            "public_config": row.public_config,
            "updated_secrets": [k for k, v in body.secrets.items() if str(v).strip()],
        },
    )
    await session.commit()
    cfg = await load_provider_config(session, name)
    return _provider_payload(name, cfg, adapter)


@router.post("/providers/{name}/test")
async def test_provider_connection(
    name: str,
    _: Staff = Depends(manage),
    session: AsyncSession = Depends(get_session),
):
    if name not in PROVIDER_NAMES:
        raise HTTPException(404, "Платёжный провайдер не найден")

    from app.services.payments.providers import get_provider

    adapter = get_provider(name)
    cfg = await load_provider_config(session, name)
    if not adapter.is_configured(cfg.public, cfg.secrets):
        return {"ok": False, "message": "Сначала заполните обязательные поля и ключи"}

    res = await adapter.test_connection(cfg)
    return {"ok": res.ok, "message": res.message}


@router.get("/manual/pending")
async def list_manual_pending(
    _: Staff = Depends(approve),
    session: AsyncSession = Depends(get_session),
):
    order_rows = (
        await session.execute(
            select(Order, User, Cover, SupportThread)
            .join(User, User.id == Order.user_id)
            .outerjoin(Cover, Cover.id == Order.cover_id)
            .outerjoin(SupportThread, SupportThread.user_id == Order.user_id)
            .where(
                or_(
                    Order.status == OrderStatus.PAYMENT_REVIEW.value,
                    and_(
                        Order.status == OrderStatus.AWAITING_PAYMENT.value,
                        Order.payment_provider == "manual",
                        User.source == "avito",
                    ),
                )
            )
            .order_by(
                case((Order.status == OrderStatus.PAYMENT_REVIEW.value, 0), else_=1),
                Order.updated_at.desc(),
                Order.id.desc(),
            )
        )
    ).all()

    unban_rows = (
        await session.execute(
            select(RobokassaPayment, User, Cover, SupportThread)
            .join(User, User.id == RobokassaPayment.user_id)
            .outerjoin(Cover, Cover.id == RobokassaPayment.cover_id)
            .outerjoin(SupportThread, SupportThread.user_id == RobokassaPayment.user_id)
            .where(RobokassaPayment.status == "review")
            .order_by(RobokassaPayment.created_at.desc(), RobokassaPayment.id.desc())
        )
    ).all()

    att_ids = {
        order.payment_proof_attachment_id
        for order, _, _, _ in order_rows
        if order.payment_proof_attachment_id is not None
    } | {
        payment.proof_attachment_id
        for payment, _, _, _ in unban_rows
        if payment.proof_attachment_id is not None
    }
    attachments: dict[int, SupportAttachment] = {}
    if att_ids:
        attachments = {
            att.id: att
            for att in await session.scalars(
                select(SupportAttachment).where(SupportAttachment.id.in_(att_ids))
            )
        }

    orders_out = [
        {
            "id": order.id,
            "order_id": order.id,
            "title": order.title or f"Заказ #{order.id}",
            "type": order.type,
            "status": order.status,
            "price": order.price,
            "payment_provider": order.payment_provider,
            "created_at": _iso(order.created_at),
            "updated_at": _iso(order.updated_at),
            "cover": cover.slug if cover else None,
            "thread_id": thread.id if thread else None,
            "client": {
                "id": user.id,
                "name": user.full_name or str(user.id),
                "username": user.username,
                "source": user.source,
            },
            "proof_attachment": (
                proof_attachment_json(attachments.get(order.payment_proof_attachment_id))
                if order.payment_proof_attachment_id is not None
                else None
            ),
        }
        for order, user, cover, thread in order_rows
    ]

    unban_out = [
        {
            "id": payment.id,
            "payment_id": payment.id,
            "amount": payment.amount,
            "status": payment.status,
            "provider": payment.provider,
            "created_at": _iso(payment.created_at),
            "cover": cover.slug if cover else None,
            "thread_id": thread.id if thread else None,
            "client": {
                "id": user.id,
                "name": user.full_name or str(user.id),
                "username": user.username,
                "source": user.source,
            },
            "proof_attachment": (
                proof_attachment_json(attachments.get(payment.proof_attachment_id))
                if payment.proof_attachment_id is not None
                else None
            ),
        }
        for payment, user, cover, thread in unban_rows
    ]

    return {
        "total": len(orders_out) + len(unban_out),
        "orders": orders_out,
        "unban_payments": unban_out,
    }


@router.get("/manual/attachments/{attachment_id}")
async def get_manual_attachment(
    attachment_id: int,
    _: Staff = Depends(approve),
    session: AsyncSession = Depends(get_session),
):
    row = await session.get(SupportAttachment, attachment_id)
    if row is None:
        raise HTTPException(404, "Файл не найден")

    linked_order = await session.scalar(
        select(Order.id).where(Order.payment_proof_attachment_id == attachment_id).limit(1)
    )
    linked_unban = (
        await session.scalar(
            select(RobokassaPayment.id)
            .where(RobokassaPayment.proof_attachment_id == attachment_id)
            .limit(1)
        )
        if linked_order is None
        else None
    )
    if linked_order is None and linked_unban is None:
        raise HTTPException(404, "Файл не найден")

    return await serve_attachment(session, row)


@router.post("/manual/orders/{order_id}/approve")
async def approve_manual_order(
    order_id: int,
    me: Staff = Depends(approve),
    session: AsyncSession = Depends(get_session),
):
    order = await session.scalar(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None:
        raise HTTPException(404, "Заказ не найден")
    if order.price is None or order.price <= 0:
        raise HTTPException(422, "У заказа не указана корректная сумма")

    is_already_paid = (
        order.status == OrderStatus.APPROVED.value
        or order.status in _FULFILLMENT
        or (order.status in _REFUNDS and order.paid_at is not None)
    )
    is_manual_approvable = order.status == OrderStatus.PAYMENT_REVIEW.value or (
        order.status == OrderStatus.AWAITING_PAYMENT.value and order.payment_provider == "manual"
    )
    if not is_already_paid and not is_manual_approvable:
        await session.rollback()
        raise HTTPException(409, "Заказ не находится в статусе проверки ручной оплаты")

    res = await finalize_order_payment(
        session,
        order_id,
        Decimal(order.price),
        provider="manual",
        approved_by=me.telegram_id,
    )
    if res.status == "not_found":
        await session.rollback()
        raise HTTPException(404, "Заказ не найден")
    if res.status == "amount_mismatch":
        await session.rollback()
        raise HTTPException(422, "Сумма оплаты не совпадает с ценой заказа")
    if res.status == "invalid_state":
        await session.rollback()
        raise HTTPException(409, "Заказ не находится в статусе ожидания или проверки оплаты")

    result_status = res.status
    order_status = res.order.status if res.order else None
    if result_status == "paid":
        await _record_manual_thread_event(
            session,
            order.user_id,
            me,
            kind=None,
            body=None,
            order_id=order_id,
        )
        await write_audit(
            session,
            me,
            "payments.manual.approve",
            str(order_id),
            {"order_id": order_id, "amount": order.price},
        )
        await session.commit()
        support_events.publish("support")
        support_events.publish("finance")
    else:
        await session.rollback()

    return {
        "ok": True,
        "status": result_status,
        "order_status": order_status,
    }


class RejectBody(BaseModel):
    reason: str = Field(default="", max_length=500)
    target_status: Literal["awaiting_payment", "rejected"] = "awaiting_payment"


@router.post("/manual/orders/{order_id}/reject")
async def reject_manual_order(
    order_id: int,
    body: RejectBody = Body(default_factory=RejectBody),
    me: Staff = Depends(approve),
    session: AsyncSession = Depends(get_session),
):
    order = await session.scalar(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None:
        raise HTTPException(404, "Заказ не найден")

    is_manual_review = order.status == OrderStatus.PAYMENT_REVIEW.value or (
        order.status == OrderStatus.AWAITING_PAYMENT.value and order.payment_provider == "manual"
    )
    if not is_manual_review:
        await session.rollback()
        raise HTTPException(409, "Заказ не находится в статусе проверки ручной оплаты")

    reason = body.reason.strip()
    order.status = body.target_status
    order.payment_proof_attachment_id = None
    session.add(
        SupportOutbox(
            user_id=order.user_id,
            order_id=order.id,
            cover_id=order.cover_id,
            kind="payment_rejected",
            body=reason,
        )
    )
    status_note = "заказ отклонён" if body.target_status == "rejected" else "возвращён в ожидание оплаты"
    note_body = f"Оплата по заказу #{order.id} отклонена ({status_note})" + (f": {reason}" if reason else "")
    await _record_manual_thread_event(
        session,
        order.user_id,
        me,
        kind="payment_rejected",
        body=note_body,
        order_id=order.id,
    )
    await write_audit(
        session,
        me,
        "payments.manual.reject",
        str(order_id),
        {
            "order_id": order_id,
            "reason": reason,
            "target_status": body.target_status,
        },
    )
    order_status = order.status
    await session.commit()
    support_events.publish("support")
    support_events.publish("finance")
    return {"ok": True, "order_status": order_status}


@router.post("/manual/unban/{payment_id}/approve")
async def approve_manual_unban(
    payment_id: int,
    me: Staff = Depends(approve),
    session: AsyncSession = Depends(get_session),
):
    payment = await session.scalar(
        select(RobokassaPayment)
        .where(RobokassaPayment.id == payment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if payment is None:
        raise HTTPException(404, "Платёж не найден")
    if payment.amount is None or payment.amount <= 0:
        raise HTTPException(422, "Некорректная сумма платежа")
    if payment.status == "paid":
        payment_status = payment.status
        await session.rollback()
        return {"ok": True, "status": "already_paid", "payment_status": payment_status}
    if not (payment.status == "review" or (payment.status == "pending" and payment.provider == "manual")):
        await session.rollback()
        raise HTTPException(409, "Платёж не находится в статусе проверки ручной оплаты")

    res = await finalize_unban_payment(
        session,
        payment_id,
        Decimal(payment.amount),
        provider="manual",
        approved_by=me.telegram_id,
    )
    if res.status == "not_found":
        await session.rollback()
        raise HTTPException(404, "Платёж или пользователь не найден")
    if res.status == "amount_mismatch":
        await session.rollback()
        raise HTTPException(422, "Сумма оплаты не совпадает со штрафом")
    if res.status == "invalid_state":
        await session.rollback()
        raise HTTPException(409, "Платёж не находится в статусе проверки оплаты")

    result_status = res.status
    payment_status = res.unban_payment.status if res.unban_payment else None
    if result_status == "paid":
        await _record_manual_thread_event(
            session,
            payment.user_id,
            me,
            kind="payment_success",
            body=f"Оплата штрафа для разблокировки #{payment.id} ({payment.amount} ₽) подтверждена сотрудником",
        )
        await write_audit(
            session,
            me,
            "payments.manual.unban_approve",
            str(payment_id),
            {"payment_id": payment_id, "amount": payment.amount},
        )
        await session.commit()
        support_events.publish("support")
        support_events.publish("finance")
    else:
        await session.rollback()

    return {
        "ok": True,
        "status": result_status,
        "payment_status": payment_status,
    }


class UnbanRejectBody(BaseModel):
    reason: str = Field(default="", max_length=500)


@router.post("/manual/unban/{payment_id}/reject")
async def reject_manual_unban(
    payment_id: int,
    body: UnbanRejectBody = Body(default_factory=UnbanRejectBody),
    me: Staff = Depends(approve),
    session: AsyncSession = Depends(get_session),
):
    payment = await session.scalar(
        select(RobokassaPayment)
        .where(RobokassaPayment.id == payment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if payment is None:
        raise HTTPException(404, "Платёж не найден")
    if payment.status != "review":
        await session.rollback()
        raise HTTPException(409, "Платёж не находится в статусе проверки оплаты")

    reason = body.reason.strip()
    payment.status = "pending"
    payment.proof_attachment_id = None
    session.add(
        SupportOutbox(
            user_id=payment.user_id,
            cover_id=payment.cover_id,
            kind="unban_rejected",
            body=reason,
        )
    )
    note_body = f"Оплата штрафа для разблокировки #{payment.id} отклонена" + (f": {reason}" if reason else "")
    await _record_manual_thread_event(
        session,
        payment.user_id,
        me,
        kind="payment_rejected",
        body=note_body,
    )
    await write_audit(
        session,
        me,
        "payments.manual.unban_reject",
        str(payment_id),
        {"payment_id": payment_id, "reason": reason},
    )
    payment_status = payment.status
    await session.commit()
    support_events.publish("support")
    support_events.publish("finance")
    return {"ok": True, "payment_status": payment_status}

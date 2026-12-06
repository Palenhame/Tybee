"""Client-side unban flow supporting online and manual payment providers."""
from __future__ import annotations

import html
import re

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import repositories as repo
from app.covers.loader import cover_text, cover_unban_fine
from app.db.models import Cover, RobokassaPayment, SupportAttachment, User, UserCover
from app.handlers.payment import answer_tybee_status, is_valid_receipt_message
from app.keyboards import inline
from app.services.client_media import collect_telegram_media
from app.services.payments.config import get_active_provider_name, load_provider_config
from app.services.payments.gateway import prepare_unban_payment
from app.services.robokassa import create_unban_payment
from app.services.support_transport import queue_support_message
from app.states import UserState
from app.support.attachments import discard

router = Router(name="ban")


@router.callback_query(F.data == "unban:pay")
async def request_unban_payment(
    call: CallbackQuery, bot: Bot, session: AsyncSession, user: User, uc: UserCover
) -> None:
    cid = uc.cover_id
    if not user.is_banned:
        await call.answer(cover_text(cid, "ANSWER_BAN_LIFTED"), show_alert=True)
        return
    under_review = await session.scalar(
        select(RobokassaPayment.id)
        .where(RobokassaPayment.user_id == user.id, RobokassaPayment.status == "review")
        .limit(1)
    )
    if under_review is not None:
        await call.answer("Оплата уже отправлена на проверку.", show_alert=True)
        return
    if await get_active_provider_name(session) == "tybee_pay":
        # Persist the invoice ID before making an external request. A retry can
        # then recover the same remote code even if the checkout request times out.
        await session.refresh(user, with_for_update=True)
        if not user.is_banned:
            await call.answer(cover_text(cid, "ANSWER_BAN_LIFTED"), show_alert=True)
            return
        await create_unban_payment(session, user, cover_id=cid, amount=cover_unban_fine(cid))
        await session.commit()
    prepared = await prepare_unban_payment(
        session,
        user,
        cover_id=cid,
        amount=cover_unban_fine(cid),
        description=cover_text(cid, "UNBAN_PAYMENT_DESCRIPTION", user_id=user.id),
    )
    if prepared is None:
        await call.answer(cover_text(cid, "ANSWER_PAYMENT_UNAVAILABLE"), show_alert=True)
        return
    payment, instruction = prepared
    if instruction.mode == "manual":
        body = re.sub(
            r"\n{3,}",
            "\n\n",
            cover_text(
                cid,
                "PAYMENT_MANUAL_UNBAN",
                amount=payment.amount,
                requisites=html.escape(instruction.requisites or ""),
                instruction=html.escape(instruction.instruction or ""),
            ),
        )
        await bot.send_message(
            user.id,
            body,
            parse_mode="HTML",
            reply_markup=inline.manual_unban_actions(cid, payment.id),
        )
    else:
        await bot.send_message(
            user.id,
            cover_text(cid, "UNBAN_PAYMENT_MESSAGE", amount=payment.amount),
            parse_mode="HTML",
            reply_markup=inline.pay_fine_url(
                cid, instruction.url or "", payment.amount,
                check_payment_id=payment.id if instruction.provider == "tybee_pay" else None,
            ),
        )
    await call.answer()


@router.callback_query(F.data.regexp(r"^unban:tybee_check:[0-9]{1,18}$"))
async def tybee_unban_status(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    payment = await session.get(RobokassaPayment, int(call.data.rsplit(":", 1)[1]))
    if payment is None or payment.user_id != user.id:
        await call.answer("Ссылка на оплату не найдена.", show_alert=True)
        return
    await answer_tybee_status(call, session, payment)


@router.callback_query(F.data.startswith("unban:manual_sent:"))
async def manual_unban_sent(
    call: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    user: User,
    uc: UserCover,
    cover: Cover,
) -> None:
    """Handle client clicking 'Я оплатил(а)' for a manual-review unban fine."""
    cid = uc.cover_id
    if not user.is_banned:
        await call.answer(cover_text(cid, "ANSWER_BAN_LIFTED"), show_alert=True)
        return
    try:
        payment_id = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        await call.answer(cover_text(cid, "ANSWER_PAYMENT_UNAVAILABLE"), show_alert=True)
        return

    payment = await session.scalar(
        select(RobokassaPayment).where(RobokassaPayment.id == payment_id).with_for_update()
    )
    if payment is None or payment.user_id != user.id:
        await call.answer("Платёж не найден.", show_alert=True)
        return
    if payment.status == "review":
        await call.answer("Оплата уже отправлена на проверку.", show_alert=True)
        return
    if payment.status != "pending":
        await call.answer("Этот платёж уже обработан.", show_alert=True)
        return

    cfg = await load_provider_config(session, "manual")
    active_provider = await get_active_provider_name(session)
    if payment.provider != "manual" and not (active_provider == "manual" and cfg.enabled):
        await call.answer("Ручная проверка оплаты недоступна для этого платежа.", show_alert=True)
        return

    require_receipt = bool(cfg.public.get("require_receipt", True))
    if require_receipt:
        uc.current_order_id = payment.id
        await repo.set_state(session, uc, UserState.AWAIT_UNBAN_RECEIPT)
        await bot.send_message(
            user.id,
            f"🧾 <b>Подтверждение оплаты штрафа</b>\n\nОтправьте в ответ фото (скриншот) или PDF-файл чека на сумму <b>{payment.amount} ₽</b>.",
            parse_mode="HTML",
        )
        await call.answer()
        return

    event = await queue_support_message(
        session,
        user,
        f"Клиент отметил оплату штрафа для разблокировки #{payment.id} на сумму {payment.amount} ₽ (ручная проверка, без чека).",
        kind="payment_review",
        external_id=f"manual_unban_review:{payment.id}:{call.id}",
        cover=cover,
    )
    if event is None:
        await call.answer("Оплата уже отправлена на проверку.", show_alert=True)
        return

    payment.status = "review"
    payment.provider = "manual"
    await bot.send_message(
        user.id,
        cover_text(cid, "PAYMENT_MANUAL_UNBAN_SENT"),
        parse_mode="HTML",
    )
    await call.answer()


async def process_unban_receipt(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    user: User,
    uc: UserCover,
    cover: Cover,
) -> None:
    """Process an uploaded receipt (photo or PDF) for a banned user's manual unban fine."""
    cid = cover.id
    if not user.is_banned:
        await repo.set_state(session, uc, UserState.MENU)
        uc.current_order_id = None
        await bot.send_message(user.id, cover_text(cid, "UNBANNED"), parse_mode="HTML")
        return

    if not is_valid_receipt_message(message):
        await bot.send_message(
            user.id,
            "Пожалуйста, отправьте фото (скриншот) или PDF-файл чека.",
        )
        return

    payment: RobokassaPayment | None = None
    if uc.current_order_id is not None:
        payment = await session.scalar(
            select(RobokassaPayment)
            .where(
                RobokassaPayment.id == uc.current_order_id,
                RobokassaPayment.user_id == user.id,
                RobokassaPayment.status == "pending",
            )
            .with_for_update()
        )
    if payment is None:
        payment = await session.scalar(
            select(RobokassaPayment)
            .where(
                RobokassaPayment.user_id == user.id,
                RobokassaPayment.status == "pending",
            )
            .order_by(RobokassaPayment.id.desc())
            .limit(1)
            .with_for_update()
        )
    if payment is None:
        await repo.set_state(session, uc, UserState.MENU)
        uc.current_order_id = None
        await bot.send_message(
            user.id,
            "Не найден ожидающий оплаты штраф. Нажмите кнопку оплаты штрафа ещё раз.",
        )
        return

    cfg = await load_provider_config(session, "manual")
    active_provider = await get_active_provider_name(session)
    if payment.provider != "manual" and not (active_provider == "manual" and cfg.enabled):
        await repo.set_state(session, uc, UserState.MENU)
        uc.current_order_id = None
        await bot.send_message(
            user.id,
            "Ручная проверка оплаты недоступна для этого платежа.",
        )
        return

    body, files = await collect_telegram_media(bot, message)
    if not files:
        await bot.send_message(
            user.id,
            "Не удалось принять файл. Приложите фото или PDF-файл чека размером не более 20 МБ.",
        )
        return

    event = await queue_support_message(
        session,
        user,
        body or f"Чек оплаты штрафа для разблокировки #{payment.id} ({payment.amount} ₽)",
        kind="payment_review",
        external_id=f"manual_unban_receipt:{payment.id}:{message.message_id}",
        cover=cover,
        attachments=files,
    )
    if event is None:
        discard(files)
        return

    payment.status = "review"
    payment.provider = "manual"

    await session.flush()
    att_id = await session.scalar(
        select(SupportAttachment.id)
        .where(SupportAttachment.inbox_id == event.id)
        .order_by(SupportAttachment.id.desc())
    )
    payment.proof_attachment_id = att_id
    await repo.set_state(session, uc, UserState.MENU)
    uc.current_order_id = None
    await bot.send_message(
        user.id,
        cover_text(cid, "PAYMENT_MANUAL_UNBAN_SENT"),
        parse_mode="HTML",
    )

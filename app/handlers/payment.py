from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import repositories as repo
from app.covers.loader import cover_text
from app.db.models import Cover, Order, OrderStatus, RobokassaPayment, SupportAttachment, User, UserCover
from app.keyboards import inline
from app.services.client_media import collect_telegram_media
from app.services.payments.base import PaymentProviderError
from app.services.payments.config import get_active_provider_name, load_provider_config
from app.services.payments.tybee_pay import check_tybee_payment
from app.services.screens import show_payment
from app.services.support_transport import queue_support_message
from app.states import UserState
from app.support.attachments import discard

router = Router(name="payment")

_ALLOWED_RECEIPT_MIMES = frozenset({
    "image/jpeg",
    "image/png",
    "image/webp",
    "application/pdf",
})


def is_valid_receipt_message(message: Message) -> bool:
    """Return True when the Telegram message carries a receipt photo or allowed document."""
    if message.photo:
        return True
    if message.document and (message.document.mime_type or "").lower() in _ALLOWED_RECEIPT_MIMES:
        return True
    return False


@router.callback_query(F.data.startswith("pay:proceed:"))
async def proceed(
    call: CallbackQuery, bot: Bot, session: AsyncSession, user: User, uc: UserCover
) -> None:
    order_id = int(call.data.split(":")[2])
    order = await repo.get_order(session, order_id)
    if order is None or order.user_id != user.id:
        await call.answer(cover_text(uc.cover_id, "ANSWER_ORDER_NOT_FOUND"), show_alert=True)
        return
    await show_payment(bot, session, user, uc, order)
    await call.answer()


async def answer_tybee_status(
    call: CallbackQuery, session: AsyncSession, target: Order | RobokassaPayment,
) -> None:
    try:
        status = await check_tybee_payment(session, target)
    except PaymentProviderError:
        await call.answer("Не удалось проверить оплату. Попробуйте чуть позже.", show_alert=True)
        return
    await session.commit()
    messages = {
        "paid": "Оплата подтверждена.",
        "active": "Оплата пока не поступила. Если вы уже оплатили, проверьте чуть позже.",
        "canceled": "Ссылка на оплату отменена.",
        "not_found": "Ссылка на оплату не найдена.",
    }
    if status == "paid" and isinstance(target, Order) and target.status == OrderStatus.REFUND_PENDING.value:
        messages["paid"] = "Оплата поступила после отмены заказа. Поддержка проверит возврат."
    await call.answer(messages[status], show_alert=True)


@router.callback_query(F.data.regexp(r"^pay:tybee_check:[0-9]{1,18}$"))
async def tybee_status(call: CallbackQuery, session: AsyncSession, user: User, uc: UserCover) -> None:
    order = await session.get(Order, int(call.data.rsplit(":", 1)[1]))
    if order is None or order.user_id != user.id:
        await call.answer(cover_text(uc.cover_id, "ANSWER_ORDER_NOT_FOUND"), show_alert=True)
        return
    await answer_tybee_status(call, session, order)


@router.callback_query(F.data.startswith("pay:manual_sent:"))
async def manual_sent(
    call: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    user: User,
    uc: UserCover,
    cover: Cover,
) -> None:
    """Handle client clicking 'Я оплатил(а)' for a manual-review order payment."""
    cid = uc.cover_id
    try:
        order_id = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        await call.answer(cover_text(cid, "ANSWER_ORDER_NOT_FOUND"), show_alert=True)
        return

    order = await repo.get_order(session, order_id)
    if order is None or order.user_id != user.id:
        await call.answer(cover_text(cid, "ANSWER_ORDER_NOT_FOUND"), show_alert=True)
        return
    if order.status == OrderStatus.PAYMENT_REVIEW.value:
        await call.answer("Оплата уже отправлена на проверку.", show_alert=True)
        return
    if order.status != OrderStatus.AWAITING_PAYMENT.value:
        await call.answer("Этот заказ нельзя отправить на проверку оплаты.", show_alert=True)
        return

    cfg = await load_provider_config(session, "manual")
    active_provider = await get_active_provider_name(session)
    if order.payment_provider != "manual" and not (active_provider == "manual" and cfg.enabled):
        await call.answer("Ручная проверка оплаты недоступна для этого заказа.", show_alert=True)
        return

    require_receipt = bool(cfg.public.get("require_receipt", True))

    if require_receipt:
        uc.current_order_id = order.id
        uc.screen_message_id = None
        await repo.set_state(session, uc, UserState.AWAIT_PAYMENT_RECEIPT)
        await bot.send_message(
            user.id,
            cover_text(
                cid,
                "PAYMENT_MANUAL_UPLOAD_RECEIPT",
                order_id=order.id,
                price=order.price,
            ),
            parse_mode="HTML",
            reply_markup=inline.back_to_menu(cid),
        )
        await call.answer()
        return

    locked_order = await session.scalar(
        select(Order).where(Order.id == order_id).with_for_update()
    )
    if locked_order is None or locked_order.user_id != user.id:
        await call.answer(cover_text(cid, "ANSWER_ORDER_NOT_FOUND"), show_alert=True)
        return
    if locked_order.status == OrderStatus.PAYMENT_REVIEW.value:
        await call.answer("Оплата уже отправлена на проверку.", show_alert=True)
        return
    if locked_order.status != OrderStatus.AWAITING_PAYMENT.value:
        await call.answer("Этот заказ нельзя отправить на проверку оплаты.", show_alert=True)
        return

    event = await queue_support_message(
        session,
        user,
        f"Клиент отметил оплату заказа #{locked_order.id} (ручная проверка, без чека).",
        order_id=locked_order.id,
        kind="payment_review",
        external_id=f"manual_review:{locked_order.id}:{call.id}",
        cover=cover,
    )
    if event is None:
        await call.answer("Оплата уже отправлена на проверку.", show_alert=True)
        return

    locked_order.status = OrderStatus.PAYMENT_REVIEW.value
    locked_order.payment_provider = "manual"
    uc.screen_message_id = None
    await bot.send_message(
        user.id,
        cover_text(cid, "PAYMENT_MANUAL_SENT", order_id=locked_order.id),
        parse_mode="HTML",
        reply_markup=inline.back_to_menu(cid),
    )
    await call.answer()


async def process_payment_receipt(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    user: User,
    uc: UserCover,
    cover: Cover,
) -> None:
    """Process an uploaded payment receipt (photo or PDF) for an order under manual review."""
    cid = cover.id
    if not is_valid_receipt_message(message):
        await bot.send_message(
            user.id,
            "Пожалуйста, отправьте фото (скриншот) или PDF-файл чека.",
            reply_markup=inline.back_to_menu(cid),
        )
        return

    if uc.current_order_id is None:
        await repo.set_state(session, uc, UserState.MENU)
        uc.screen_message_id = None
        await bot.send_message(
            user.id,
            cover_text(cid, "ANSWER_ORDER_NOT_FOUND"),
            reply_markup=inline.back_to_menu(cid),
        )
        return

    order = await session.scalar(
        select(Order).where(Order.id == uc.current_order_id).with_for_update()
    )
    if order is None or order.user_id != user.id:
        await repo.set_state(session, uc, UserState.MENU)
        uc.current_order_id = None
        uc.screen_message_id = None
        await bot.send_message(
            user.id,
            cover_text(cid, "ANSWER_ORDER_NOT_FOUND"),
            reply_markup=inline.back_to_menu(cid),
        )
        return
    if order.status == OrderStatus.PAYMENT_REVIEW.value:
        await repo.set_state(session, uc, UserState.MENU)
        uc.screen_message_id = None
        await bot.send_message(
            user.id,
            "Оплата по этому заказу уже отправлена на проверку.",
            reply_markup=inline.back_to_menu(cid),
        )
        return
    if order.status != OrderStatus.AWAITING_PAYMENT.value:
        await repo.set_state(session, uc, UserState.MENU)
        uc.screen_message_id = None
        await bot.send_message(
            user.id,
            "Этот заказ нельзя отправить на проверку оплаты.",
            reply_markup=inline.back_to_menu(cid),
        )
        return

    cfg = await load_provider_config(session, "manual")
    active_provider = await get_active_provider_name(session)
    if order.payment_provider != "manual" and not (active_provider == "manual" and cfg.enabled):
        await repo.set_state(session, uc, UserState.MENU)
        uc.screen_message_id = None
        await bot.send_message(
            user.id,
            "Ручная проверка оплаты недоступна для этого заказа.",
            reply_markup=inline.back_to_menu(cid),
        )
        return

    body, files = await collect_telegram_media(bot, message)
    if not files:
        await bot.send_message(
            user.id,
            "Не удалось принять файл. Приложите фото или PDF-файл чека размером не более 20 МБ.",
            reply_markup=inline.back_to_menu(cid),
        )
        return

    event = await queue_support_message(
        session,
        user,
        body or f"Чек оплаты по заказу #{order.id}",
        order_id=order.id,
        kind="payment_review",
        external_id=f"manual_receipt:{order.id}:{message.message_id}",
        cover=cover,
        attachments=files,
    )
    if event is None:
        discard(files)
        return

    order.status = OrderStatus.PAYMENT_REVIEW.value
    order.payment_provider = "manual"

    await session.flush()
    att_id = await session.scalar(
        select(SupportAttachment.id)
        .where(SupportAttachment.inbox_id == event.id)
        .order_by(SupportAttachment.id.desc())
    )
    order.payment_proof_attachment_id = att_id
    await repo.set_state(session, uc, UserState.MENU)
    uc.screen_message_id = None
    await bot.send_message(
        user.id,
        cover_text(cid, "PAYMENT_MANUAL_SENT", order_id=order.id),
        parse_mode="HTML",
        reply_markup=inline.back_to_menu(cid),
    )

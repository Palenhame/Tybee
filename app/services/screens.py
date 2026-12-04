"""High-level screen renderers built on top of the navigation engine."""
from __future__ import annotations

import html
import re

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from app import repositories as repo
from app.assets import Banner
from app.covers.loader import cover_text
from app.covers.spec import CAPTION_LIMIT
from app.db.models import User, UserCover
from app.keyboards import inline
from app.services.navigation import _drop_screen, show_screen
from app.services.payments.gateway import prepare_order_payment
from app.states import UserState

_TAG_RE = re.compile(r"<[^>]+>")


def _collapse_blank_lines(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", text)


def _plain_len(html_text: str) -> int:
    return len(html.unescape(_TAG_RE.sub("", html_text)))


async def show_menu(
    bot: Bot, session: AsyncSession, user: User, uc: UserCover, *, force_new: bool = False
) -> None:
    await repo.set_state(session, uc, UserState.MENU)
    uc.current_order_id = None
    cid = uc.cover_id
    await show_screen(
        bot,
        session,
        user,
        uc,
        Banner.WELCOME,
        cover_text(cid, "WELCOME"),
        inline.main_menu(cid),
        force_new=force_new,
    )


async def show_payment(bot: Bot, session: AsyncSession, user: User, uc: UserCover, order) -> None:
    cid = uc.cover_id
    instruction = await prepare_order_payment(session, order)
    if instruction is None:
        await show_screen(
            bot,
            session,
            user,
            uc,
            Banner.PAYMENT,
            cover_text(cid, "PAYMENT_UNAVAILABLE"),
            inline.back_to_menu(cid),
        )
        return
    if instruction.mode == "manual":
        caption = _collapse_blank_lines(
            cover_text(
                cid,
                "PAYMENT_MANUAL",
                order_id=order.id,
                title=html.escape(order.title or ""),
                price=order.price,
                requisites=html.escape(instruction.requisites or ""),
                instruction=html.escape(instruction.instruction or ""),
            )
        )
        if _plain_len(caption) > CAPTION_LIMIT:
            await _drop_screen(bot, session, user, uc)
            await bot.send_message(
                user.id,
                caption,
                parse_mode="HTML",
                reply_markup=inline.manual_payment_actions(cid, order.id),
            )
            return
        await show_screen(
            bot,
            session,
            user,
            uc,
            Banner.PAYMENT,
            caption,
            inline.manual_payment_actions(cid, order.id),
        )
        return
    caption = cover_text(
        cid,
        "PAYMENT",
        order_id=order.id,
        title=html.escape(order.title or ""),
        price=order.price,
    )
    await show_screen(
        bot,
        session,
        user,
        uc,
        Banner.PAYMENT,
        caption,
        inline.payment_actions(
            cid, instruction.url or "", check_order_id=order.id if instruction.provider == "tybee_pay" else None,
        ),
    )

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import aiohttp
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Order, OrderStatus, RobokassaPayment, User
from app.services.payments.base import (
    PaymentInstruction,
    PaymentProviderError,
    PaymentTargetKind,
    ProviderRuntimeConfig,
)
from app.services.payments.config import get_active_provider_name, load_provider_config
from app.services.payments.providers import get_provider
from app.services.payments.settlement import remember_payment_reference
from app.services.payments.tybee_pay import prepare_tybee_pay
from app.services.robokassa import TARGET_KIND_PARAM, create_unban_payment

logger = logging.getLogger(__name__)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_cached_url_valid(
    cached_provider: str | None,
    cached_url: str | None,
    cached_at: datetime | None,
    *,
    provider: str,
    kind: PaymentTargetKind,
    cfg: ProviderRuntimeConfig,
) -> bool:
    if cached_provider != provider or not cached_url:
        return False

    created_utc = _as_utc(cached_at)
    updated_utc = _as_utc(cfg.updated_at)

    if provider == "robokassa":
        if parse_qs(urlsplit(cached_url).query).get(TARGET_KIND_PARAM) != [kind]:
            return False
        if updated_utc is not None:
            return created_utc is not None and created_utc >= updated_utc
        return True

    if created_utc is None:
        return False
    if updated_utc is not None and created_utc < updated_utc:
        return False

    if provider == "yookassa":
        return datetime.now(timezone.utc) - created_utc < timedelta(minutes=8)

    try:
        expire_minutes = int(cfg.public.get("expire_minutes", 60))
    except (TypeError, ValueError):
        expire_minutes = 60
    effective_minutes = min(expire_minutes, 60)
    if effective_minutes <= 1:
        ttl_seconds = 30
    else:
        margin = min(5, max(1, effective_minutes // 5))
        ttl_seconds = (effective_minutes - margin) * 60
    return datetime.now(timezone.utc) - created_utc < timedelta(seconds=ttl_seconds)


async def prepare_order_payment(
    session: AsyncSession,
    order: Order,
    *,
    description: str | None = None,
    http_session: aiohttp.ClientSession | None = None,
) -> PaymentInstruction | None:
    """Create or return cached payment instruction for an order using the active provider."""
    order = await session.get(Order, order.id, with_for_update=True, populate_existing=True)
    if order is None or order.status != OrderStatus.AWAITING_PAYMENT.value or order.price is None or order.price <= 0:
        return None

    provider = await get_active_provider_name(session)
    if order.payment_provider == "tybee_pay" and order.payment_url:
        provider = "tybee_pay"
    cfg = await load_provider_config(session, provider)
    adapter = get_provider(provider)
    if not adapter.is_configured(cfg.public, cfg.secrets):
        return None

    if provider == "tybee_pay":
        try:
            return await prepare_tybee_pay(session, order, cfg, http_session)
        except PaymentProviderError as exc:
            logger.warning("Failed to prepare Tybee Pay link for order %s: %s", order.id, exc)
            return None

    desc = description or order.title or f"Заказ #{order.id}"

    if provider == "manual":
        await remember_payment_reference(session, order)
        order.payment_provider = "manual"
        order.external_payment_id = None
        order.payment_url = order.payment_url_created_at = None
        await session.flush()
        return await adapter.create_payment(
            invoice_id=order.id,
            amount=order.price,
            description=desc,
            kind="order",
            config=cfg,
            http_session=http_session,
        )

    if _is_cached_url_valid(
        order.payment_provider,
        order.payment_url,
        order.payment_url_created_at,
        provider=provider,
        kind="order",
        cfg=cfg,
    ):
        return PaymentInstruction(
            provider=provider,
            mode="redirect",
            url=order.payment_url,
            external_id=order.external_payment_id,
        )

    try:
        instruction = await adapter.create_payment(
            invoice_id=order.id,
            amount=order.price,
            description=desc,
            kind="order",
            config=cfg,
            http_session=http_session,
        )
    except PaymentProviderError as exc:
        logger.warning("Failed to create %s payment for order %s: %s", provider, order.id, exc)
        return None

    await remember_payment_reference(session, order)
    order.payment_provider = provider
    order.external_payment_id = instruction.external_id
    order.payment_url = instruction.url
    order.payment_url_created_at = datetime.now(timezone.utc)
    await session.flush()
    return instruction


async def prepare_unban_payment(
    session: AsyncSession,
    user: User,
    *,
    cover_id: int | None = None,
    amount: int | None = None,
    description: str,
    http_session: aiohttp.ClientSession | None = None,
) -> tuple[RobokassaPayment, PaymentInstruction] | None:
    """Create or reuse an unban invoice and return it with a payment instruction."""
    provider = await get_active_provider_name(session)
    cfg = await load_provider_config(session, provider)
    adapter = get_provider(provider)
    if not adapter.is_configured(cfg.public, cfg.secrets):
        return None

    payment = await create_unban_payment(session, user, cover_id=cover_id, amount=amount)
    if payment.status == "review":
        return None

    if payment.provider == "tybee_pay" and payment.payment_url and provider != "tybee_pay":
        provider = "tybee_pay"
        cfg = await load_provider_config(session, provider)
    if provider == "tybee_pay":
        if not user.is_banned or not get_provider(provider).is_configured(cfg.public, cfg.secrets):
            return None
        try:
            instruction = await prepare_tybee_pay(session, payment, cfg, http_session)
            return (payment, instruction) if instruction is not None else None
        except PaymentProviderError as exc:
            logger.warning("Failed to prepare Tybee Pay link for unban invoice %s: %s", payment.id, exc)
            return None

    if provider == "manual":
        await remember_payment_reference(session, payment)
        payment.provider = "manual"
        payment.external_id = None
        payment.payment_url = payment.payment_url_created_at = None
        await session.flush()
        instruction = await adapter.create_payment(
            invoice_id=payment.id,
            amount=payment.amount,
            description=description,
            kind="unban",
            config=cfg,
            http_session=http_session,
        )
        return (payment, instruction)

    if _is_cached_url_valid(
        payment.provider,
        payment.payment_url,
        payment.payment_url_created_at,
        provider=provider,
        kind="unban",
        cfg=cfg,
    ):
        return (
            payment,
            PaymentInstruction(
                provider=provider,
                mode="redirect",
                url=payment.payment_url,
                external_id=payment.external_id,
            ),
        )

    try:
        instruction = await adapter.create_payment(
            invoice_id=payment.id,
            amount=payment.amount,
            description=description,
            kind="unban",
            config=cfg,
            http_session=http_session,
        )
    except PaymentProviderError as exc:
        logger.warning("Failed to create %s unban payment %s: %s", provider, payment.id, exc)
        return None

    await remember_payment_reference(session, payment)
    payment.provider = provider
    payment.external_id = instruction.external_id
    payment.payment_url = instruction.url
    payment.payment_url_created_at = datetime.now(timezone.utc)
    await session.flush()
    return (payment, instruction)

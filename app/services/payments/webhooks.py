from __future__ import annotations

import logging

from aiohttp import web

from app.db.base import session_factory
from app.robokassa_webhook import _payment_page
from app.services.payments.base import (
    PROVIDER_NAMES,
    PaymentProviderError,
    WebhookVerificationError,
)
from app.services.payments.config import load_provider_config
from app.services.payments.providers import get_provider
from app.services.payments.settlement import (
    finalize_order_payment,
    finalize_unban_payment,
    resolve_robokassa_target,
    resolve_target_by_external_id,
)
from app.services.payments.tybee_pay import settle_tybee_webhook

logger = logging.getLogger(__name__)


async def handle_payment_success(_request: web.Request) -> web.Response:
    return _payment_page(
        "Оплата выполнена",
        "Подтверждение заказа и его дальнейший статус придут в Telegram. Эту страницу можно закрыть.",
    )


async def handle_payment_fail(_request: web.Request) -> web.Response:
    return _payment_page(
        "Оплата не завершена",
        "Вернитесь в Telegram и попробуйте оплатить заказ ещё раз. Эту страницу можно закрыть.",
    )


async def handle_provider_webhook(request: web.Request) -> web.Response:
    """Handle incoming payment provider webhooks uniformly."""
    provider = request.match_info.get("provider", "")
    if provider not in PROVIDER_NAMES or provider == "manual":
        return web.Response(status=404, text="Unknown payment provider")
    if provider == "tybee_pay" and request.method != "POST":
        return web.Response(status=405, headers={"Allow": "POST"})

    adapter = get_provider(provider)
    async with session_factory() as session:
        cfg = await load_provider_config(session, provider)
    if not adapter.is_configured(cfg.public, cfg.secrets):
        return web.Response(status=503, text=f"{provider} is not configured")

    content_type = (request.content_type or "").lower()
    form_data: dict[str, str] | None = None
    if request.method == "POST" and content_type == "multipart/form-data":
        post_data = await request.post()
        form_data = {str(k): str(v) for k, v in post_data.items() if isinstance(v, str)}
        raw_body = b""
    else:
        raw_body = await request.read()
        if request.method == "POST" and (
            content_type == "application/x-www-form-urlencoded"
            or provider == "robokassa"
        ):
            post_data = await request.post()
            form_data = {str(k): str(v) for k, v in post_data.items() if isinstance(v, str)}

    from app.avito_webhook import resolve_client_ip

    client_ip = resolve_client_ip(request)
    try:
        event = await adapter.verify_and_parse_webhook(
            headers=request.headers,
            query=request.query,
            raw_body=raw_body,
            form_data=form_data,
            client_ip=client_ip,
            config=cfg,
        )
    except WebhookVerificationError as exc:
        logger.warning("Rejected %s webhook from %s: %s", provider, client_ip, exc)
        return web.Response(status=403, text="Payment webhook verification failed")
    except PaymentProviderError as exc:
        logger.warning("Provider error verifying %s webhook: %s", provider, exc)
        return web.Response(status=502, text="Payment provider verification failed")

    if event.status == "ignored":
        return web.Response(status=200, text="OK")

    if event.amount is None or not event.amount.is_finite() or event.amount <= 0:
        return web.Response(status=400, text="Invalid payment amount")

    async with session_factory() as session:
        if provider == "tybee_pay":
            if not event.external_id:
                return web.Response(status=400, text="Missing payment link code")
            settled = await settle_tybee_webhook(session, event.external_id, event.amount, event.raw_order_id)
            if settled is None:
                return web.Response(status=503, text="Payment link not registered yet")
            if not settled:
                return web.Response(status=409, text="Payment cannot be processed")
            await session.commit()
            return web.json_response({"ok": True})

        if provider == "robokassa":
            target_id = event.target_id
            target_kind = await resolve_robokassa_target(session, event)
        else:
            if not event.external_id:
                return web.Response(status=400, text="Missing provider payment ID")
            target_kind, target_id = await resolve_target_by_external_id(
                session, provider, event.external_id
            )
            if target_kind is not None and (
                (event.target_kind is not None and event.target_kind != target_kind)
                or (event.target_id is not None and event.target_id != target_id)
            ):
                return web.Response(status=409, text="Payment target mismatch")

        if target_kind is None or target_id is None:
            return web.Response(status=404, text="Payment target not found")

        if target_kind == "unban":
            result = await finalize_unban_payment(
                session,
                target_id,
                event.amount,
                provider=provider,
                external_id=event.external_id,
            )
        else:
            result = await finalize_order_payment(
                session,
                target_id,
                event.amount,
                provider=provider,
                external_id=event.external_id,
            )

        if result.status in {"paid", "already_paid", "paid_after_cancel"}:
            await session.commit()
            if provider == "robokassa":
                return web.Response(text=f"OK{target_id}")
            return web.json_response({"ok": True})
        if result.status == "not_found":
            return web.Response(status=404, text="Payment target not found")
        if result.status == "amount_mismatch":
            return web.Response(status=400, text="Invalid payment amount")
        return web.Response(status=409, text="Payment cannot be processed")

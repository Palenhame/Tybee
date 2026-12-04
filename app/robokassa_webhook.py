from __future__ import annotations

from decimal import Decimal, InvalidOperation

from aiohttp import web
from sqlalchemy import select

from app.db.base import session_factory
from app.db.models import RobokassaPayment
from app.services.payments.base import ProviderRuntimeConfig, WebhookVerificationError
from app.services.payments.config import load_provider_config
from app.services.payments.providers import get_provider
from app.services.payments.settlement import finalize_order_payment, finalize_unban_payment
from app.services.robokassa import load_robokassa_config

_DEFAULT_LOAD_ROBOKASSA_CONFIG = load_robokassa_config


def _payment_page(title: str, message: str) -> web.Response:
    return web.Response(
        text=(
            "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{title}</title></head>"
            "<body style=\"font-family:sans-serif;max-width:640px;margin:15vh auto;padding:24px;text-align:center\">"
            f"<h1>{title}</h1><p>{message}</p></body></html>"
        ),
        content_type="text/html",
    )


async def handle_robokassa_success(_request: web.Request) -> web.Response:
    return _payment_page(
        "Оплата выполнена",
        "Подтверждение заказа и его дальнейший статус придут в Telegram. Эту страницу можно закрыть.",
    )


async def handle_robokassa_fail(_request: web.Request) -> web.Response:
    return _payment_page(
        "Оплата не завершена",
        "Вернитесь в Telegram и попробуйте оплатить заказ ещё раз. Эту страницу можно закрыть.",
    )


async def process_robokassa_result(params: dict[str, str]) -> web.Response:
    out_sum = params.get("OutSum", "")
    inv_id = params.get("InvId", "")
    signature = params.get("SignatureValue", "")
    if not out_sum or not inv_id or not signature:
        return web.Response(status=400, text="Missing payment parameters")
    try:
        order_id = int(inv_id)
        amount = Decimal(out_sum)
        if order_id <= 0 or not amount.is_finite() or amount <= 0:
            raise ValueError
    except (ValueError, InvalidOperation):
        return web.Response(status=400, text="Invalid payment parameters")

    adapter = get_provider("robokassa")
    async with session_factory() as session:
        if load_robokassa_config is not _DEFAULT_LOAD_ROBOKASSA_CONFIG:
            rk_config = await load_robokassa_config(session)
            cfg = ProviderRuntimeConfig(
                provider="robokassa",
                enabled=rk_config.ready,
                public={
                    "shop_id": rk_config.shop_id,
                    "hash_algorithm": rk_config.hash_algorithm,
                    "is_test": rk_config.test,
                },
                secrets={
                    "password1": rk_config.password1,
                    "password2": rk_config.password2,
                },
            )
        else:
            cfg = await load_provider_config(session, "robokassa")

        if not adapter.is_configured(cfg.public, cfg.secrets):
            return web.Response(status=503, text="Robokassa is not configured")

        try:
            event = await adapter.verify_and_parse_webhook(
                headers={},
                query={},
                raw_body=b"",
                form_data=params,
                client_ip=None,
                config=cfg,
            )
        except WebhookVerificationError:
            return web.Response(status=403, text="Invalid signature")

        target_id = event.target_id or order_id
        event_amount = event.amount or amount
        is_unban = (
            await session.scalar(select(RobokassaPayment.id).where(RobokassaPayment.id == target_id))
            is not None
        )
        if is_unban:
            result = await finalize_unban_payment(
                session,
                target_id,
                event_amount,
                provider="robokassa",
            )
        else:
            result = await finalize_order_payment(
                session,
                target_id,
                event_amount,
                provider="robokassa",
            )

        if result.status in {"paid", "already_paid", "paid_after_cancel"}:
            if result.status in {"paid", "paid_after_cancel"}:
                await session.commit()
            return web.Response(text=f"OK{target_id}")
        if result.status == "not_found":
            if result.order is None and result.unban_payment is None:
                return web.Response(status=404, text="Order not found")
            return web.Response(status=404, text="Customer not found")
        if result.status == "amount_mismatch":
            return web.Response(status=400, text="Invalid payment amount")
        if is_unban:
            return web.Response(status=409, text="Payment cannot be processed")
        return web.Response(status=409, text="Order cannot be paid")


async def handle_robokassa_result(request: web.Request) -> web.Response:
    params = dict(request.query)
    if request.method == "POST":
        params.update(await request.post())
    return await process_robokassa_result(params)

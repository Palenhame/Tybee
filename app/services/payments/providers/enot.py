from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from urllib.parse import quote

import aiohttp

from app.services.payments.base import (
    PaymentInstruction,
    PaymentProvider,
    PaymentProviderError,
    ProviderRuntimeConfig,
    TestResult,
    WebhookEvent,
    WebhookVerificationError,
)
from app.services.payments.providers import (
    _header_ci,
    _http_session,
    _parse_int_range,
    _parse_invoice_target,
    _validate_optional_http_url,
)

_ENOT_API_BASE = "https://api.enot.io"


class EnotProvider(PaymentProvider):
    """Enot.io payment provider adapter."""

    name = "enot"
    secret_fields = ("api_key", "webhook_secret")

    def is_configured(self, public: dict[str, Any], secrets: dict[str, str]) -> bool:
        shop_id = str(public.get("shop_id") or "").strip()
        api_key = str(secrets.get("api_key") or "").strip()
        webhook_secret = str(secrets.get("webhook_secret") or "").strip()
        return bool(shop_id and api_key and webhook_secret)

    def validate_public_config(self, public: dict[str, Any]) -> dict[str, Any]:
        shop_id = str(public.get("shop_id") or "").strip()
        if not shop_id:
            raise ValueError("Укажите shop_id Enot.io")
        expire_minutes = _parse_int_range(
            public.get("expire_minutes"),
            field="expire_minutes",
            default=60,
            min_val=10,
            max_val=43200,
        )
        return {
            "shop_id": shop_id,
            "expire_minutes": expire_minutes,
            "success_url": _validate_optional_http_url(public.get("success_url"), field="success_url"),
            "fail_url": _validate_optional_http_url(public.get("fail_url"), field="fail_url"),
            "hook_url": _validate_optional_http_url(public.get("hook_url"), field="hook_url"),
        }

    async def create_payment(
        self,
        *,
        invoice_id: int,
        amount: int,
        description: str,
        kind: Literal["order", "unban"],
        config: ProviderRuntimeConfig,
        http_session: aiohttp.ClientSession | None = None,
    ) -> PaymentInstruction:
        shop_id = str(config.public.get("shop_id") or "").strip()
        api_key = str(config.secrets.get("api_key") or "").strip()
        if not (shop_id and api_key):
            raise PaymentProviderError("Enot.io is not configured")

        payload: dict[str, Any] = {
            "amount": float(amount),
            "order_id": f"{invoice_id}-{kind}-{uuid.uuid4().hex[:8]}",
            "currency": "RUB",
            "shop_id": shop_id,
            "comment": description[:255],
            "expire": int(config.public.get("expire_minutes") or 60),
        }
        for key in ("success_url", "fail_url", "hook_url"):
            val = str(config.public.get(key) or "").strip()
            if val:
                payload[key] = val

        headers = {
            "x-api-key": api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        try:
            async with _http_session(http_session) as client:
                async with client.post(
                    f"{_ENOT_API_BASE}/invoice/create",
                    json=payload,
                    headers=headers,
                ) as response:
                    if response.status >= 400:
                        body_text = await response.text()
                        raise PaymentProviderError(
                            f"Enot.io create_payment failed with HTTP {response.status}: {body_text[:200]}"
                        )
                    body = await response.json()
        except PaymentProviderError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise PaymentProviderError(f"Enot.io API error: {exc}") from exc

        data = body.get("data") if isinstance(body, dict) else None
        url = data.get("url") if isinstance(data, dict) else None
        ext_id = data.get("id") if isinstance(data, dict) else None
        if not url or not ext_id:
            raise PaymentProviderError("Enot.io response missing data.url or data.id")
        return PaymentInstruction(
            provider=self.name,
            mode="redirect",
            url=str(url),
            external_id=str(ext_id),
        )

    async def verify_and_parse_webhook(
        self,
        *,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        raw_body: bytes,
        form_data: Mapping[str, str] | None,
        client_ip: str | None,
        config: ProviderRuntimeConfig,
        http_session: aiohttp.ClientSession | None = None,
    ) -> WebhookEvent:
        del query, form_data, client_ip, http_session
        signature = _header_ci(headers, "x-api-sha256-signature")
        if not signature:
            raise WebhookVerificationError("Missing Enot.io signature header")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookVerificationError("Invalid Enot.io JSON payload") from exc
        if not isinstance(payload, dict):
            raise WebhookVerificationError("Enot.io payload must be a JSON object")

        webhook_secret = str(config.secrets.get("webhook_secret") or "").strip()
        if not webhook_secret:
            raise WebhookVerificationError("Enot.io webhook_secret is not configured")

        secret_bytes = webhook_secret.encode("utf-8")
        sig_norm = signature.lower()
        sorted_unescaped = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        sorted_ascii = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        canonical_variants = (
            raw_body,
            sorted_unescaped.encode("utf-8"),
            sorted_unescaped.replace("/", r"\/").encode("utf-8"),
            sorted_ascii.encode("utf-8"),
            sorted_ascii.replace("/", r"\/").encode("utf-8"),
        )
        if not any(
            hmac.compare_digest(
                hmac.new(secret_bytes, variant, hashlib.sha256).hexdigest(),
                sig_norm,
            )
            for variant in canonical_variants
        ):
            raise WebhookVerificationError("Invalid Enot.io webhook signature")

        ext_raw = payload.get("invoice_id")
        ext_id = str(ext_raw) if ext_raw is not None and str(ext_raw) else None
        try:
            event_type = int(payload.get("type", 1))
        except (TypeError, ValueError):
            event_type = -1

        if payload.get("status") != "success" or event_type != 1:
            return WebhookEvent(
                provider=self.name,
                external_id=ext_id,
                target_id=None,
                amount=None,
                status="ignored",
            )

        currency = str(payload.get("currency") or "").strip().upper()
        if currency != "RUB":
            raise WebhookVerificationError("Enot.io payment currency is not RUB")

        try:
            amount = Decimal(str(payload["amount"]))
            if not amount.is_finite() or amount <= 0:
                raise ValueError
        except (KeyError, ValueError, InvalidOperation) as exc:
            raise WebhookVerificationError("Invalid Enot.io payment amount") from exc

        raw_order_id = payload.get("order_id")
        target_id, target_kind = _parse_invoice_target(raw_order_id)
        return WebhookEvent(
            provider=self.name,
            external_id=ext_id,
            target_id=target_id,
            target_kind=target_kind,
            amount=amount,
            status="succeeded",
            raw_order_id=str(raw_order_id) if raw_order_id is not None else None,
        )

    async def test_connection(
        self,
        config: ProviderRuntimeConfig,
        http_session: aiohttp.ClientSession | None = None,
    ) -> TestResult:
        if not self.is_configured(config.public, config.secrets):
            return TestResult(
                False,
                "Enot.io не настроен: укажите shop_id, api_key и webhook_secret",
            )

        shop_id = str(config.public.get("shop_id") or "").strip()
        api_key = str(config.secrets.get("api_key") or "").strip()
        headers = {"x-api-key": api_key, "Accept": "application/json"}

        try:
            async with _http_session(http_session) as client:
                async with client.get(
                    f"{_ENOT_API_BASE}/shops/{quote(shop_id, safe='')}/payment-tariffs",
                    headers=headers,
                ) as response:
                    if response.status == 200:
                        return TestResult(True, "Подключение к Enot.io успешно")
                    if response.status in (401, 403):
                        return TestResult(
                            False,
                            f"Ошибка авторизации Enot.io (HTTP {response.status})",
                        )
                    return TestResult(False, f"Enot.io вернул HTTP {response.status}")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return TestResult(False, f"Сетевая ошибка Enot.io: {exc}")

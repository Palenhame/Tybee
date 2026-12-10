from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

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

_LAVA_API_BASE = "https://api.lava.ru/business"


def _sign_lava(raw: bytes, key: str) -> str:
    return hmac.new(key.encode("utf-8"), raw, hashlib.sha256).hexdigest()


class LavaProvider(PaymentProvider):
    """Lava payment provider adapter."""

    name = "lava"
    secret_fields = ("secret_key", "webhook_key")

    def is_configured(self, public: dict[str, Any], secrets: dict[str, str]) -> bool:
        shop_id = str(public.get("shop_id") or "").strip()
        secret_key = str(secrets.get("secret_key") or "").strip()
        webhook_key = str(secrets.get("webhook_key") or "").strip()
        return bool(shop_id and secret_key and webhook_key)

    def validate_public_config(self, public: dict[str, Any]) -> dict[str, Any]:
        shop_id = str(public.get("shop_id") or "").strip()
        if not shop_id:
            raise ValueError("Укажите shop_id Lava")
        expire_minutes = _parse_int_range(
            public.get("expire_minutes"),
            field="expire_minutes",
            default=60,
            min_val=1,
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
        secret_key = str(config.secrets.get("secret_key") or "").strip()
        if not (shop_id and secret_key):
            raise PaymentProviderError("Lava is not configured")

        payload: dict[str, Any] = {
            "sum": float(amount),
            "orderId": f"{invoice_id}-{kind}-{uuid.uuid4().hex[:8]}",
            "shopId": shop_id,
            "expire": int(config.public.get("expire_minutes") or 60),
            "comment": description[:255],
        }
        for src_key, dst_key in (
            ("hook_url", "hookUrl"),
            ("success_url", "successUrl"),
            ("fail_url", "failUrl"),
        ):
            val = str(config.public.get(src_key) or "").strip()
            if val:
                payload[dst_key] = val

        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Signature": _sign_lava(raw, secret_key),
        }

        try:
            async with _http_session(http_session) as client:
                async with client.post(
                    f"{_LAVA_API_BASE}/invoice/create",
                    data=raw,
                    headers=headers,
                ) as response:
                    if response.status >= 400:
                        body_text = await response.text()
                        raise PaymentProviderError(
                            f"Lava create_payment failed with HTTP {response.status}: {body_text[:200]}"
                        )
                    body = await response.json()
        except PaymentProviderError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise PaymentProviderError(f"Lava API error: {exc}") from exc

        data = body.get("data") if isinstance(body, dict) else None
        url = data.get("url") if isinstance(data, dict) else None
        ext_id = data.get("id") if isinstance(data, dict) else None
        if not url or not ext_id:
            raise PaymentProviderError("Lava response missing data.url or data.id")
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
        signature = _header_ci(headers, "Authorization", "Signature")
        if not signature:
            raise WebhookVerificationError("Missing Lava signature header")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookVerificationError("Invalid Lava JSON payload") from exc
        if not isinstance(payload, dict):
            raise WebhookVerificationError("Lava payload must be a JSON object")

        webhook_key = str(config.secrets.get("webhook_key") or "").strip()
        if not webhook_key:
            raise WebhookVerificationError("Lava webhook_key is not configured")

        sig_norm = signature.lower()
        sorted_unescaped = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        sorted_ascii = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        candidates = (
            raw_body,
            sorted_unescaped.encode("utf-8"),
            sorted_unescaped.replace("/", r"\/").encode("utf-8"),
            sorted_ascii.encode("utf-8"),
            sorted_ascii.replace("/", r"\/").encode("utf-8"),
        )
        if not any(hmac.compare_digest(_sign_lava(candidate, webhook_key), sig_norm) for candidate in candidates):
            raise WebhookVerificationError("Invalid Lava webhook signature")

        ext_raw = payload.get("invoice_id")
        ext_id = str(ext_raw) if ext_raw is not None and str(ext_raw) else None

        if payload.get("status") != "success":
            return WebhookEvent(
                provider=self.name,
                external_id=ext_id,
                target_id=None,
                amount=None,
                status="ignored",
            )

        raw_currency = payload.get("currency")
        if raw_currency is not None and str(raw_currency).strip().upper() != "RUB":
            raise WebhookVerificationError("Lava payment currency is not RUB")

        try:
            amount = Decimal(str(payload["amount"]))
            if not amount.is_finite() or amount <= 0:
                raise ValueError
        except (KeyError, ValueError, InvalidOperation) as exc:
            raise WebhookVerificationError("Invalid Lava payment amount") from exc

        raw_order_id = payload.get("order_id") or payload.get("orderId")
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
                "Lava не настроена: укажите shop_id, secret_key и webhook_key",
            )

        shop_id = str(config.public.get("shop_id") or "").strip()
        secret_key = str(config.secrets.get("secret_key") or "").strip()
        raw = json.dumps({"shopId": shop_id}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Signature": _sign_lava(raw, secret_key),
        }

        try:
            async with _http_session(http_session) as client:
                async with client.post(
                    f"{_LAVA_API_BASE}/invoice/get-available-tariffs",
                    data=raw,
                    headers=headers,
                ) as response:
                    if response.status == 200:
                        return TestResult(True, "Подключение к Lava успешно")
                    if response.status in (401, 403):
                        return TestResult(
                            False,
                            f"Ошибка авторизации Lava (HTTP {response.status})",
                        )
                    return TestResult(False, f"Lava вернула HTTP {response.status}")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return TestResult(False, f"Сетевая ошибка Lava: {exc}")

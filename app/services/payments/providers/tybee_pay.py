from __future__ import annotations

import hmac
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import urlsplit

import aiohttp

from app.config import get_settings
from app.services.payments.base import (
    PaymentConfigError,
    PaymentInstruction,
    PaymentProvider,
    PaymentProviderError,
    ProviderRuntimeConfig,
    TestResult,
    WebhookEvent,
    WebhookVerificationError,
)
from app.services.payments.providers import _header_ci, _http_session

TYBEE_PAY_MIN_AMOUNT_RUB = 10

_API = "https://tybee.ru/paylinks-api/v1"
_PUBLIC_LINK = "https://tybee.ru/paylink/"
_KEY = re.compile(r"typ_(?:test|live)_[A-Za-z0-9_-]+_[A-Za-z0-9_-]+")
_CODE = re.compile(r"[A-Za-z0-9_-]{6,32}")
_REFERENCE = re.compile(r"tybee-pay:(order|unban):([1-9][0-9]{0,17})(?::([1-9][0-9]{0,8}))?")


@dataclass(frozen=True)
class Paylink:
    code: str
    url: str
    amount_kop: int
    status: str


class TybeePayProvider(PaymentProvider):
    name = "tybee_pay"
    secret_fields = ("api_key",)

    def is_configured(self, public: dict[str, Any], secrets: dict[str, str]) -> bool:
        return bool(public.get("callback_url") and _KEY.fullmatch(secrets.get("api_key", "")))

    def validate_public_config(self, public: dict[str, Any]) -> dict[str, Any]:
        callback_url = str(public.get("callback_url") or "").strip()
        try:
            parts = urlsplit(callback_url)
            valid = parts.scheme == "https" and parts.hostname and not (parts.username or parts.password or parts.fragment)
        except ValueError:
            valid = False
        if not valid or len(callback_url) > 500 or any(c.isspace() for c in callback_url):
            raise PaymentConfigError("Укажите публичный HTTPS URL вебхука Tybee Pay длиной до 500 символов")
        return {"callback_url": callback_url}

    async def _request(
        self, method: str, path: str, config: ProviderRuntimeConfig,
        http_session: aiohttp.ClientSession | None, *,
        payload: dict[str, Any] | None = None, missing_ok: bool = False,
    ) -> dict[str, Any] | None:
        try:
            async with _http_session(http_session) as http:
                request = http.get if method == "GET" else http.post
                kwargs = {"json": payload} if payload is not None else {}
                async with request(
                    f"{_API}{path}", headers={"Authorization": f"Bearer {config.secrets['api_key']}"},
                    allow_redirects=False, **kwargs,
                ) as response:
                    data = await response.json()
                    status = response.status
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise PaymentProviderError("Tybee Pay: API недоступен или вернул неверный ответ") from exc
        if isinstance(data, dict):
            if status == 404 and missing_ok and data.get("error") == "not_found":
                return None
            if 200 <= status < 300 and data.get("ok") is True:
                return data
        raise PaymentProviderError(f"Tybee Pay: запрос отклонён (HTTP {status})")

    @staticmethod
    def _parse_link(data: Any, *, expected_code: str | None = None) -> Paylink:
        if not isinstance(data, dict):
            raise PaymentProviderError("Tybee Pay: неверный формат платёжной ссылки")
        code = data.get("code")
        status = data.get("status")
        amount = data.get("amount_kop")
        url = data.get("url")
        if (
            not isinstance(code, str) or not _CODE.fullmatch(code)
            or (expected_code is not None and code != expected_code)
            or status not in ("active", "paid", "canceled")
            or type(amount) is not int or amount < 1000
            or url not in (f"{_PUBLIC_LINK}{code}", f"{_PUBLIC_LINK}{code}?tybpaylink=1")
        ):
            raise PaymentProviderError("Tybee Pay: некорректные реквизиты платёжной ссылки")
        return Paylink(code, url, amount, status)

    @staticmethod
    def link_code(reference: str) -> str:
        secret = get_settings().web_session_secret.strip().encode()
        if not secret:
            raise PaymentProviderError("Tybee Pay: WEB_SESSION_SECRET не настроен")
        return "tb_" + hmac.digest(secret, reference.encode(), "sha256").hex()[:29]

    def recover_target(self, code: str, reference: str) -> tuple[str, int, int] | None:
        match = _REFERENCE.fullmatch(reference)
        if match is None or not hmac.compare_digest(code, self.link_code(reference)):
            return None
        return match[1], int(match[2]), int(match[3] or "1")

    async def get_link(
        self, code: str, config: ProviderRuntimeConfig,
        http_session: aiohttp.ClientSession | None = None,
    ) -> Paylink | None:
        data = await self._request("GET", f"/paylinks/{code}", config, http_session, missing_ok=True)
        return self._parse_link(data.get("paylink"), expected_code=code) if data is not None else None

    async def create_link(
        self, *, invoice_id: int, amount: int, kind: Literal["order", "unban"],
        config: ProviderRuntimeConfig, http_session: aiohttp.ClientSession | None = None, attempt: int = 1,
    ) -> Paylink:
        if amount < TYBEE_PAY_MIN_AMOUNT_RUB:
            raise PaymentProviderError(f"Tybee Pay: минимальная сумма оплаты — {TYBEE_PAY_MIN_AMOUNT_RUB} ₽")
        # The partner API ignores Idempotency-Key but supports a caller-supplied code.
        # Recover the same invoice after a timeout or a rolled-back local transaction.
        reference = f"tybee-pay:{kind}:{invoice_id}"
        if attempt > 1:
            reference = f"{reference}:{attempt}"
        code = self.link_code(reference)
        link = await self.get_link(code, config, http_session)
        if link is None:
            try:
                data = await self._request(
                    "POST", "/paylinks", config, http_session,
                    payload={
                        "code": code,
                        "title": "Оплата заказа Tybee" if kind == "order" else "Восстановление доступа Tybee",
                        "price": amount,
                        "amount_kop": amount * 100,
                        "comment": reference,
                        "callback_url": config.public["callback_url"],
                    },
                )
                link = self._parse_link(data.get("paylink"), expected_code=code)
            except PaymentProviderError:
                link = await self.get_link(code, config, http_session)
                if link is None:
                    raise
        if link.amount_kop != amount * 100:
            raise PaymentProviderError("Tybee Pay: сумма ссылки отличается от суммы счёта")
        return link

    async def create_payment(
        self, *, invoice_id: int, amount: int, description: str, kind: Literal["order", "unban"],
        config: ProviderRuntimeConfig, http_session: aiohttp.ClientSession | None = None,
    ) -> PaymentInstruction:
        link = await self.create_link(invoice_id=invoice_id, amount=amount, kind=kind, config=config, http_session=http_session)
        if link.status != "active":
            raise PaymentProviderError("Tybee Pay: ссылка уже закрыта")
        return PaymentInstruction(provider=self.name, mode="redirect", url=link.url, external_id=link.code)

    async def cancel_link(
        self, code: str, config: ProviderRuntimeConfig,
        http_session: aiohttp.ClientSession | None = None,
    ) -> Paylink | None:
        try:
            await self._request("POST", f"/paylinks/{code}/cancel", config, http_session, payload={})
        except PaymentProviderError:
            link = await self.get_link(code, config, http_session)
            if link is None or link.status == "active":
                raise
            return link
        return await self.get_link(code, config, http_session)

    async def verify_and_parse_webhook(
        self, *, headers: Mapping[str, str], query: Mapping[str, str], raw_body: bytes,
        form_data: Mapping[str, str] | None, client_ip: str | None,
        config: ProviderRuntimeConfig, http_session: aiohttp.ClientSession | None = None,
    ) -> WebhookEvent:
        timestamp = _header_ci(headers, "X-Tybee-Timestamp") or ""
        signature = _header_ci(headers, "X-Tybee-Signature") or ""
        if not re.fullmatch(r"[0-9]{1,15}", timestamp) or not re.fullmatch(r"v1=[0-9a-f]{64}", signature):
            raise WebhookVerificationError("Invalid Tybee Pay signature")
        message = timestamp.encode() + b"." + raw_body
        expected = hmac.digest(config.secrets["api_key"].encode(), message, "sha256")
        previous_key_used = False
        if not hmac.compare_digest(signature[3:], expected.hex()):
            old_key = config.secrets.get("previous_api_key", "")
            expires = config.secrets.get("previous_api_key_until", "")
            previous_key_used = bool(
                old_key and expires.isascii() and expires.isdecimal() and int(expires) > time.time()
                and hmac.compare_digest(signature[3:], hmac.digest(old_key.encode(), message, "sha256").hex())
            )
            if not previous_key_used:
                raise WebhookVerificationError("Invalid Tybee Pay signature")
        try:
            data = json.loads(raw_body)
        except (ValueError, UnicodeError) as exc:
            raise PaymentProviderError("Tybee Pay: неверный JSON вебхука") from exc
        delivery = _header_ci(headers, "X-Tybee-Delivery")
        if (
            not isinstance(data, dict) or data.get("event") != "paylink.paid"
            or _header_ci(headers, "X-Tybee-Event") != "paylink.paid"
            or not delivery or data.get("event_id") != delivery
        ):
            raise PaymentProviderError("Tybee Pay: неизвестное событие вебхука")
        payload = data.get("paylink")
        link = self._parse_link(payload)
        if link.status != "paid":
            raise PaymentProviderError("Tybee Pay: ссылка в вебхуке не оплачена")
        if previous_key_used:
            # A retired key can signal a payment, but only the current API can confirm it.
            confirmed = await self.get_link(link.code, config, http_session)
            if confirmed is None or confirmed.status != "paid" or confirmed.amount_kop != link.amount_kop:
                raise PaymentProviderError("Tybee Pay: API не подтвердил оплату после смены ключа")
        return WebhookEvent(
            provider=self.name, external_id=link.code, target_id=None,
            amount=Decimal(link.amount_kop) / 100, status="succeeded",
            raw_order_id=payload.get("comment") if isinstance(payload.get("comment"), str) else None,
        )

    async def test_connection(
        self, config: ProviderRuntimeConfig, http_session: aiohttp.ClientSession | None = None,
    ) -> TestResult:
        try:
            await self._request("GET", "/products", config, http_session)
        except PaymentProviderError as exc:
            return TestResult(False, str(exc))
        return TestResult(True, "API Tybee Pay принял ключ")

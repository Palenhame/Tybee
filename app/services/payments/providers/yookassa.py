from __future__ import annotations

import asyncio
import ipaddress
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
from app.services.payments.providers import _http_session, _parse_positive_int, _parse_target_kind

_YOOKASSA_API_BASE = "https://api.yookassa.ru/v3"

YOOKASSA_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "185.71.76.0/27",
        "185.71.77.0/27",
        "77.75.153.0/25",
        "77.75.154.128/25",
        "77.75.156.11/32",
        "77.75.156.35/32",
        "2a02:5180::/32",
    )
)


def is_yookassa_ip(ip_str: str | None) -> bool:
    """Return True if the given IP address belongs to documented YooKassa webhook subnets."""
    if not ip_str:
        return False
    try:
        address = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address in network for network in YOOKASSA_NETWORKS)


class YooKassaProvider(PaymentProvider):
    """YooKassa payment provider adapter."""

    name = "yookassa"
    secret_fields = ("secret_key",)

    def is_configured(self, public: dict[str, Any], secrets: dict[str, str]) -> bool:
        shop_id = str(public.get("shop_id") or "").strip()
        return_url = str(public.get("return_url") or "").strip()
        secret_key = str(secrets.get("secret_key") or "").strip()
        return bool(shop_id and return_url.startswith(("http://", "https://")) and secret_key)

    def validate_public_config(self, public: dict[str, Any]) -> dict[str, Any]:
        shop_id = str(public.get("shop_id") or "").strip()
        if not shop_id:
            raise ValueError("Укажите shop_id ЮKassa")
        return_url = str(public.get("return_url") or "").strip()
        if not return_url.startswith(("http://", "https://")):
            raise ValueError("return_url должен начинаться с http:// или https://")
        return {
            "shop_id": shop_id,
            "return_url": return_url,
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
        return_url = str(config.public.get("return_url") or "").strip()
        secret_key = str(config.secrets.get("secret_key") or "").strip()
        if not (shop_id and return_url and secret_key):
            raise PaymentProviderError("YooKassa is not configured")

        payload = {
            "amount": {"value": f"{amount:.2f}", "currency": "RUB"},
            "confirmation": {"type": "redirect", "return_url": return_url},
            "capture": True,
            "description": description[:128],
            "metadata": {"order_id": str(invoice_id), "kind": kind},
        }
        headers = {
            "Idempotence-Key": str(uuid.uuid4()),
            "Authorization": aiohttp.encode_basic_auth(shop_id, secret_key),
        }

        try:
            async with _http_session(http_session) as client:
                async with client.post(
                    f"{_YOOKASSA_API_BASE}/payments",
                    json=payload,
                    headers=headers,
                ) as response:
                    if response.status >= 400:
                        body_text = await response.text()
                        raise PaymentProviderError(
                            f"YooKassa create_payment failed with HTTP {response.status}: {body_text[:200]}"
                        )
                    data = await response.json()
        except PaymentProviderError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise PaymentProviderError(f"YooKassa API error: {exc}") from exc

        if not isinstance(data, dict):
            raise PaymentProviderError("YooKassa returned non-object JSON")
        confirmation = data.get("confirmation")
        url = confirmation.get("confirmation_url") if isinstance(confirmation, dict) else None
        ext_id = data.get("id")
        if not url or not ext_id:
            raise PaymentProviderError("YooKassa response missing confirmation_url or id")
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
        del headers, query, form_data
        if not is_yookassa_ip(client_ip):
            raise WebhookVerificationError("Untrusted YooKassa IP")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookVerificationError("Invalid YooKassa JSON payload") from exc
        if not isinstance(payload, dict):
            raise WebhookVerificationError("YooKassa payload must be a JSON object")

        obj = payload.get("object")
        obj_dict = obj if isinstance(obj, dict) else {}
        raw_payment_id = obj_dict.get("id")
        payment_id = str(raw_payment_id).strip() if raw_payment_id else ""

        if payload.get("event") != "payment.succeeded":
            return WebhookEvent(
                provider=self.name,
                external_id=payment_id or None,
                target_id=None,
                amount=None,
                status="ignored",
            )

        if not payment_id:
            raise WebhookVerificationError("Missing YooKassa payment id")

        shop_id = str(config.public.get("shop_id") or "").strip()
        secret_key = str(config.secrets.get("secret_key") or "").strip()
        auth_headers = {"Authorization": aiohttp.encode_basic_auth(shop_id, secret_key)}

        try:
            async with _http_session(http_session) as client:
                async with client.get(
                    f"{_YOOKASSA_API_BASE}/payments/{quote(payment_id, safe='')}",
                    headers=auth_headers,
                ) as response:
                    if response.status == 404:
                        raise WebhookVerificationError("YooKassa payment not found")
                    if response.status >= 400:
                        raise PaymentProviderError(
                            f"YooKassa verification GET failed with HTTP {response.status}"
                        )
                    remote = await response.json()
        except (WebhookVerificationError, PaymentProviderError):
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise PaymentProviderError(f"YooKassa verification API error: {exc}") from exc

        if not isinstance(remote, dict):
            raise PaymentProviderError("YooKassa verification response is not a JSON object")
        if remote.get("status") != "succeeded":
            raise WebhookVerificationError("YooKassa payment status is not succeeded")

        amount_obj = remote.get("amount")
        if not isinstance(amount_obj, dict) or amount_obj.get("currency") != "RUB":
            raise WebhookVerificationError("YooKassa payment currency is not RUB")

        try:
            amount = Decimal(str(amount_obj["value"]))
            if not amount.is_finite() or amount <= 0:
                raise ValueError
        except (KeyError, ValueError, InvalidOperation) as exc:
            raise WebhookVerificationError("Invalid YooKassa payment amount") from exc

        remote_id = remote.get("id")
        if remote_id is not None and remote_id != payment_id:
            raise WebhookVerificationError("YooKassa payment ID mismatch")

        metadata = remote.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        raw_order_id = metadata.get("order_id")
        target_id = _parse_positive_int(raw_order_id)
        target_kind = _parse_target_kind(metadata.get("kind"))
        if (raw_order_id is not None or target_kind is not None) and target_id is None:
            raise WebhookVerificationError("Invalid payment target ID")

        return WebhookEvent(
            provider=self.name,
            external_id=payment_id,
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
            return TestResult(False, "ЮKassa не настроена: укажите shop_id, secret_key и return_url")

        shop_id = str(config.public.get("shop_id") or "").strip()
        secret_key = str(config.secrets.get("secret_key") or "").strip()
        auth_headers = {"Authorization": aiohttp.encode_basic_auth(shop_id, secret_key)}

        try:
            async with _http_session(http_session) as client:
                async with client.get(f"{_YOOKASSA_API_BASE}/me", headers=auth_headers) as response:
                    if response.status == 200:
                        return TestResult(True, "Подключение к ЮKassa успешно")
                    if response.status in (401, 403):
                        return TestResult(
                            False,
                            f"Ошибка авторизации ЮKassa (HTTP {response.status})",
                        )
                    return TestResult(False, f"ЮKassa вернула HTTP {response.status}")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return TestResult(False, f"Сетевая ошибка ЮKassa: {exc}")

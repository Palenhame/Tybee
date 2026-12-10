from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import aiohttp

from app.services.payments.base import (
    PaymentConfigError,
    PaymentProvider,
    PaymentTargetKind,
    WebhookVerificationError,
)

_DEFAULT_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)


@asynccontextmanager
async def _http_session(
    http_session: aiohttp.ClientSession | None,
) -> AsyncIterator[aiohttp.ClientSession]:
    if http_session is not None:
        yield http_session
        return
    async with aiohttp.ClientSession(timeout=_DEFAULT_HTTP_TIMEOUT) as created:
        yield created


def _header_ci(headers: Mapping[str, str], *names: str) -> str | None:
    lowered = {k.lower(): v for k, v in headers.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _parse_bool(value: Any, *, field: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ValueError(f"Поле {field} должно быть логическим значением")


def _parse_int_range(value: Any, *, field: str, default: int, min_val: int, max_val: int) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        raise ValueError(f"Поле {field} должно быть целым числом")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Поле {field} должно быть целым числом") from exc
    if not (min_val <= parsed <= max_val):
        raise ValueError(f"Поле {field} должно быть в диапазоне {min_val}..{max_val}")
    return parsed


def _validate_optional_http_url(value: Any, *, field: str) -> str:
    url = str(value or "").strip()
    if url and not url.startswith(("http://", "https://")):
        raise ValueError(f"Поле {field} должно начинаться с http:// или https://")
    return url


def _parse_positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _parse_target_kind(value: Any) -> PaymentTargetKind | None:
    if value is None:
        return None
    if value == "order":
        return "order"
    if value == "unban":
        return "unban"
    raise WebhookVerificationError("Invalid payment target kind")


def _parse_invoice_target(value: Any) -> tuple[int | None, PaymentTargetKind | None]:
    if value is None or isinstance(value, bool):
        return None, None
    parts = str(value).strip().split("-", 2)
    target_id = _parse_positive_int(parts[0])
    # Older providers' invoices have just the numeric ID or ID plus a random suffix.
    kind = _parse_target_kind(parts[1]) if len(parts) == 3 else None
    if kind is not None and target_id is None:
        raise WebhookVerificationError("Invalid payment target ID")
    return target_id, kind


from app.services.payments.providers.enot import EnotProvider
from app.services.payments.providers.lava import LavaProvider
from app.services.payments.providers.manual import ManualProvider
from app.services.payments.providers.robokassa import RobokassaProvider
from app.services.payments.providers.tybee_pay import TybeePayProvider
from app.services.payments.providers.yookassa import YooKassaProvider

tybee_pay_provider = TybeePayProvider()

_PROVIDERS: dict[str, PaymentProvider] = {
    provider.name: provider
    for provider in (
        RobokassaProvider(),
        YooKassaProvider(),
        EnotProvider(),
        LavaProvider(),
        tybee_pay_provider,
        ManualProvider(),
    )
}


def get_provider(name: str) -> PaymentProvider:
    """Return registered payment provider adapter by name or raise PaymentConfigError."""
    provider = _PROVIDERS.get(name)
    if provider is None:
        raise PaymentConfigError(f"Unknown payment provider: {name}")
    return provider


def all_providers() -> dict[str, PaymentProvider]:
    """Return a copy of all registered payment provider adapters."""
    return dict(_PROVIDERS)


__all__ = ["all_providers", "get_provider"]

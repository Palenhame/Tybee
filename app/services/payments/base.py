from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    import aiohttp

PROVIDER_NAMES = ("robokassa", "yookassa", "enot", "lava", "tybee_pay", "manual")

PROVIDER_LABELS = {
    "robokassa": "Robokassa",
    "yookassa": "ЮKassa",
    "enot": "Enot.io",
    "lava": "Lava",
    "tybee_pay": "Tybee Pay",
    "manual": "Ручная проверка",
}
PaymentTargetKind = Literal["order", "unban"]


class PaymentConfigError(ValueError):
    """Raised when payment provider configuration is missing or invalid."""


class PaymentProviderError(RuntimeError):
    """Raised when a payment provider API call fails or returns invalid data."""


class WebhookVerificationError(PermissionError):
    """Raised when an incoming payment webhook fails signature or origin verification."""


@dataclass(frozen=True)
class ProviderRuntimeConfig:
    provider: str
    enabled: bool
    public: dict[str, Any]
    secrets: dict[str, str]
    updated_at: datetime | None = None

    @property
    def ready(self) -> bool:
        return self.enabled


@dataclass(frozen=True)
class PaymentInstruction:
    provider: str
    mode: Literal["redirect", "manual"]
    url: str | None = None
    external_id: str | None = None
    requisites: str | None = None
    instruction: str | None = None
    require_receipt: bool = False


@dataclass(frozen=True)
class WebhookEvent:
    provider: str
    external_id: str | None
    target_id: int | None
    amount: Decimal | None
    status: Literal["succeeded", "ignored"]
    raw_order_id: str | None = None
    target_kind: PaymentTargetKind | None = None


@dataclass(frozen=True)
class TestResult:
    ok: bool
    message: str


class PaymentProvider(ABC):
    """Base interface for all payment provider adapters."""

    name: str
    secret_fields: tuple[str, ...]

    @abstractmethod
    def is_configured(self, public: dict[str, Any], secrets: dict[str, str]) -> bool:
        """Return True when public and secret config contain everything needed to accept payments."""

    @abstractmethod
    def validate_public_config(self, public: dict[str, Any]) -> dict[str, Any]:
        """Validate and normalize provider public config; raise ValueError on invalid fields."""

    @abstractmethod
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
        """Create a payment invoice or return manual payment instructions."""

    @abstractmethod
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
        """Verify authenticity of an incoming webhook and parse it into a normalized event."""

    @abstractmethod
    async def test_connection(
        self,
        config: ProviderRuntimeConfig,
        http_session: aiohttp.ClientSession | None = None,
    ) -> TestResult:
        """Verify provider credentials/connectivity without creating a real charge."""

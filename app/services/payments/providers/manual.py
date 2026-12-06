from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

import aiohttp

from app.services.payments.base import (
    PaymentInstruction,
    PaymentProvider,
    ProviderRuntimeConfig,
    TestResult,
    WebhookEvent,
    WebhookVerificationError,
)
from app.services.payments.providers import _parse_bool


MAX_REQUISITES_LEN = 400
MAX_INSTRUCTION_LEN = 400
MAX_COMBINED_LEN = 650

STRUCTURED_FIELDS = (
    "sbp_phone",
    "card_number",
    "account_number",
    "bank_name",
    "recipient_name",
    "extra_requisites",
)
PRIMARY_REQUISITE_FIELDS = (
    "sbp_phone",
    "card_number",
    "account_number",
    "extra_requisites",
)
STRUCTURED_FIELD_LIMITS: dict[str, tuple[str, int]] = {
    "sbp_phone": ("Телефон для СБП", 32),
    "card_number": ("Номер карты", 32),
    "account_number": ("Номер счёта", 64),
    "bank_name": ("Банк", 80),
    "recipient_name": ("Получатель", 100),
    "extra_requisites": ("Дополнительные реквизиты", 200),
}


def _clean_single_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def format_manual_requisites(public: Mapping[str, Any]) -> str:
    """Format structured manual payment fields into a readable client-facing block."""
    sbp_phone = _clean_single_line(public.get("sbp_phone"))
    card_number = _clean_single_line(public.get("card_number"))
    account_number = _clean_single_line(public.get("account_number"))
    bank_name = _clean_single_line(public.get("bank_name"))
    recipient_name = _clean_single_line(public.get("recipient_name"))
    extra_requisites = str(public.get("extra_requisites") or "").strip()

    lines: list[str] = []
    if sbp_phone:
        lines.append(f"СБП: {sbp_phone}")
    if card_number:
        lines.append(f"Карта: {card_number}")
    if account_number:
        lines.append(f"Счёт: {account_number}")
    if bank_name:
        lines.append(f"Банк: {bank_name}")
    if recipient_name:
        lines.append(f"Получатель: {recipient_name}")
    if extra_requisites:
        lines.append(extra_requisites)
    return "\n".join(lines)


def _resolve_requisites(public: Mapping[str, Any]) -> str:
    return str(public.get("requisites") or "").strip() or format_manual_requisites(public)


class ManualProvider(PaymentProvider):
    """Manual payment verification provider (requisites + staff confirmation)."""

    name = "manual"
    secret_fields: tuple[str, ...] = ()

    def is_configured(self, public: dict[str, Any], secrets: dict[str, str]) -> bool:
        del secrets
        return bool(_resolve_requisites(public))

    def validate_public_config(self, public: dict[str, Any]) -> dict[str, Any]:
        is_structured = any(key in public for key in STRUCTURED_FIELDS)
        cleaned: dict[str, str] = {}
        if is_structured:
            for field in STRUCTURED_FIELDS:
                raw = public.get(field)
                val = str(raw or "").strip() if field == "extra_requisites" else _clean_single_line(raw)
                label, limit = STRUCTURED_FIELD_LIMITS[field]
                if len(val) > limit:
                    raise ValueError(f"Поле «{label}» не должно превышать {limit} символов")
                cleaned[field] = val
            if not any(cleaned[field] for field in PRIMARY_REQUISITE_FIELDS):
                raise ValueError(
                    "Укажите хотя бы один способ перевода: телефон СБП, номер карты, номер счёта или дополнительные реквизиты"
                )
            requisites = format_manual_requisites(cleaned)
        else:
            requisites = str(public.get("requisites") or "").strip()
            if not requisites:
                raise ValueError("Укажите реквизиты для ручной оплаты")

        if len(requisites) > MAX_REQUISITES_LEN:
            raise ValueError(f"Реквизиты не должны превышать {MAX_REQUISITES_LEN} символов")
        instruction = str(public.get("instruction") or "").strip()
        if len(instruction) > MAX_INSTRUCTION_LEN:
            raise ValueError(f"Инструкция не должна превышать {MAX_INSTRUCTION_LEN} символов")
        if len(requisites) + len(instruction) > MAX_COMBINED_LEN:
            raise ValueError(
                f"Суммарная длина реквизитов и инструкции не должна превышать {MAX_COMBINED_LEN} символов"
            )
        require_receipt = _parse_bool(
            public.get("require_receipt"),
            field="require_receipt",
            default=True,
        )
        result: dict[str, Any] = {
            "requisites": requisites,
            "instruction": instruction,
            "require_receipt": require_receipt,
        }
        if is_structured:
            result.update(cleaned)
        return result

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
        del invoice_id, amount, description, kind, http_session
        return PaymentInstruction(
            provider=self.name,
            mode="manual",
            requisites=_resolve_requisites(config.public),
            instruction=str(config.public.get("instruction") or "").strip(),
            require_receipt=bool(config.public.get("require_receipt", True)),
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
        del headers, query, raw_body, form_data, client_ip, config, http_session
        raise WebhookVerificationError("Manual provider does not accept webhooks")

    async def test_connection(
        self,
        config: ProviderRuntimeConfig,
        http_session: aiohttp.ClientSession | None = None,
    ) -> TestResult:
        del http_session
        if _resolve_requisites(config.public):
            return TestResult(True, "Реквизиты для ручной оплаты заданы")
        return TestResult(False, "Не указаны реквизиты для ручной оплаты")

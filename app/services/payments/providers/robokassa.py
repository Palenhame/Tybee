from __future__ import annotations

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
from app.services.payments.providers import _parse_bool, _parse_target_kind
from app.services.robokassa import (
    HASH_ALGORITHMS,
    TARGET_KIND_PARAM,
    RobokassaConfig,
    build_payment_link,
    valid_result_signature,
)


def _to_robokassa_config(public: Mapping[str, Any], secrets: Mapping[str, str]) -> RobokassaConfig:
    algo = str(public.get("hash_algorithm") or "MD5").strip().upper().replace("-", "")
    if algo not in HASH_ALGORITHMS:
        algo = "MD5"
    return RobokassaConfig(
        shop_id=str(public.get("shop_id") or "").strip(),
        password1=str(secrets.get("password1") or ""),
        password2=str(secrets.get("password2") or ""),
        hash_algorithm=algo,
        test=bool(public.get("is_test", False)),
    )


class RobokassaProvider(PaymentProvider):
    """Robokassa payment provider adapter."""

    name = "robokassa"
    secret_fields = ("password1", "password2")

    def is_configured(self, public: dict[str, Any], secrets: dict[str, str]) -> bool:
        shop_id = str(public.get("shop_id") or "").strip()
        password1 = str(secrets.get("password1") or "")
        password2 = str(secrets.get("password2") or "")
        algo = str(public.get("hash_algorithm") or "MD5").strip().upper().replace("-", "")
        return bool(shop_id and password1 and password2 and algo in HASH_ALGORITHMS)

    def validate_public_config(self, public: dict[str, Any]) -> dict[str, Any]:
        shop_id = str(public.get("shop_id") or "").strip()
        if not shop_id:
            raise ValueError("Укажите идентификатор магазина (shop_id)")
        raw_algo = public.get("hash_algorithm", "MD5")
        algo = str(raw_algo or "MD5").strip().upper().replace("-", "")
        if algo not in HASH_ALGORITHMS:
            raise ValueError(f"Неподдерживаемый алгоритм хеширования: {raw_algo}")
        is_test = _parse_bool(public.get("is_test"), field="is_test", default=False)
        return {
            "shop_id": shop_id,
            "hash_algorithm": algo,
            "is_test": is_test,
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
        del http_session
        rk_cfg = _to_robokassa_config(config.public, config.secrets)
        url = build_payment_link(invoice_id, amount, description, config=rk_cfg, kind=kind)
        if not url:
            raise PaymentProviderError("Failed to build Robokassa payment link")
        return PaymentInstruction(
            provider=self.name,
            mode="redirect",
            url=url,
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
        del headers, raw_body, client_ip, http_session
        params: dict[str, str] = dict(query)
        if form_data:
            params.update(form_data)

        out_sum = str(params.get("OutSum") or "")
        inv_id_raw = str(params.get("InvId") or "")
        signature = str(params.get("SignatureValue") or "")
        if not out_sum or not inv_id_raw or not signature:
            raise WebhookVerificationError("Missing Robokassa payment parameters")

        try:
            inv_id = int(inv_id_raw)
            amount = Decimal(out_sum)
            if inv_id <= 0 or not amount.is_finite() or amount <= 0:
                raise ValueError
        except (ValueError, InvalidOperation) as exc:
            raise WebhookVerificationError("Invalid Robokassa payment parameters") from exc

        rk_cfg = _to_robokassa_config(config.public, config.secrets)
        target_kind = _parse_target_kind(params.get(TARGET_KIND_PARAM))
        if not rk_cfg.ready or not valid_result_signature(
            out_sum, inv_id_raw, signature, config=rk_cfg, kind=target_kind,
        ):
            raise WebhookVerificationError("Invalid Robokassa signature")

        return WebhookEvent(
            provider=self.name,
            external_id=None,
            target_id=inv_id,
            target_kind=target_kind,
            amount=amount,
            status="succeeded",
            raw_order_id=inv_id_raw,
        )

    async def test_connection(
        self,
        config: ProviderRuntimeConfig,
        http_session: aiohttp.ClientSession | None = None,
    ) -> TestResult:
        del http_session
        if not self.is_configured(config.public, config.secrets):
            return TestResult(False, "Robokassa не настроена: укажите shop_id, password1 и password2")
        rk_cfg = _to_robokassa_config(config.public, config.secrets)
        url = build_payment_link(1, 100, "Test payment", config=rk_cfg)
        if not url:
            return TestResult(False, "Не удалось сформировать тестовую ссылку Robokassa")
        return TestResult(True, "Настройки Robokassa корректны, тестовая ссылка сформирована")

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "site" / "backend"))

from aiogram.types import CallbackQuery, Message
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.avito_webhook import _requests, create_web_application
from app.db.base import Base, migrate_payment_settings
from app.db.models import (
    AuditLog,
    Cover,
    FinanceOperation,
    Order,
    OrderStatus,
    PaymentProviderConfig,
    PaymentSettings,
    RobokassaPayment,
    RobokassaSettings,
    Staff,
    StaffRole,
    SupportInbox,
    SupportOutbox,
    SupportThread,
    SupportThreadMessage,
    TybeePayLink,
    User,
    UserCover,
)
from app.finance import payroll
from app.handlers.ban import process_unban_receipt
from app.handlers.payment import process_payment_receipt
from app.middlewares import _allowed_while_banned
from app.services.payments.base import PaymentProviderError, ProviderRuntimeConfig, WebhookVerificationError
from app.services.payments.config import load_provider_config, save_provider_config, set_active_provider
from app.services.payments.gateway import prepare_order_payment, prepare_unban_payment
from app.services.payments.providers.enot import EnotProvider
from app.services.payments.providers.lava import LavaProvider
from app.services.payments.providers.manual import ManualProvider
from app.services.payments.providers.tybee_pay import TybeePayProvider
from app.services.payments.providers.yookassa import YooKassaProvider
from app.services.payments.settlement import finalize_order_payment, resolve_target_by_external_id
from app.services.payments.tybee_pay import check_tybee_payment, reconcile_due_tybee_links
from app.services.screens import show_payment
from app.services.secret_box import decrypt_secret, encrypt_secret
from app.states import UserState
from app.support.actions import change_order_status
from app.support.attachments import StoredFile
from panel.permissions import Perm, perms_of
from panel.routes.payments import (
    ActiveProviderBody,
    ProviderUpdateBody,
    RejectBody,
    UnbanRejectBody,
    approve as approve_perm,
    approve_manual_order,
    approve_manual_unban,
    get_payment_settings,
    list_manual_pending,
    manage as manage_perm,
    reject_manual_order,
    reject_manual_unban,
    update_active_provider,
    update_provider_config,
)

_SECRET_SETTINGS = SimpleNamespace(web_session_secret="test-panel-secret-key")
_TYBEE_API_KEY = "typ_test_fixture_synthetic_key"


def _tybee_paylink(
    kind: str, target_id: int, amount_kop: int, status: str = "active", *, attempt: int = 1,
) -> dict[str, object]:
    reference = f"tybee-pay:{kind}:{target_id}"
    if attempt > 1:
        reference = f"{reference}:{attempt}"
    code = "tb_" + hmac.new(
        _SECRET_SETTINGS.web_session_secret.encode(), reference.encode(), hashlib.sha256,
    ).hexdigest()[:29]
    return {"code": code, "url": f"https://tybee.ru/paylink/{code}", "amount_kop": amount_kop, "status": status}


def _tybee_callback(link: dict[str, object]) -> tuple[bytes, dict[str, str]]:
    body = json.dumps({"event": "paylink.paid", "event_id": "plc_test_delivery", "paylink": link}).encode()
    ts = "1796371200"
    signature = hmac.new(_TYBEE_API_KEY.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return body, {
        "Content-Type": "application/json", "X-Tybee-Event": "paylink.paid",
        "X-Tybee-Timestamp": ts, "X-Tybee-Signature": f"v1={signature}", "X-Tybee-Delivery": "plc_test_delivery",
    }


class _FakeResponse:
    def __init__(self, status: int, data: object = None, text: str = "") -> None:
        self.status = status
        self._data = data
        self._text = text

    async def json(self) -> object:
        return self._data

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeHttpSession:
    def __init__(self, responses: list[_FakeResponse] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def _next(self, method: str, url: str, **kwargs: object) -> _FakeResponse:
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError(f"Unexpected HTTP {method} to {url}")
        return self.responses.pop(0)

    def post(self, url: str, **kwargs: object) -> _FakeResponse:
        return self._next("POST", url, **kwargs)

    def get(self, url: str, **kwargs: object) -> _FakeResponse:
        return self._next("GET", url, **kwargs)


def _sign_enot(payload: dict[str, object], webhook_secret: str) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hmac.new(webhook_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def _sign_lava(raw_body: bytes, key: str) -> str:
    return hmac.new(key.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


class PaymentsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        _requests.clear()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.factory() as session:
            session.add(User(id=1001, full_name="Customer", is_banned=False))
            session.add(
                Order(
                    id=150_000_000,
                    user_id=1001,
                    type="personal",
                    status=OrderStatus.AWAITING_PAYMENT.value,
                    title="Order 1",
                    price=100,
                )
            )
            session.add(
                Staff(
                    telegram_id=2001,
                    display_name="Admin",
                    role=StaffRole.ADMIN.value,
                    is_active=True,
                )
            )
            session.add(
                Staff(
                    telegram_id=2002,
                    display_name="Finance",
                    role=StaffRole.FINANCE_MANAGER.value,
                    is_active=True,
                )
            )
            session.add(
                Staff(
                    telegram_id=2003,
                    display_name="Manager1",
                    role=StaffRole.CLIENT_MANAGER_1.value,
                    is_active=True,
                )
            )
            await session.commit()

    async def asyncTearDown(self) -> None:
        _requests.clear()
        await self.engine.dispose()

    async def _configure_provider(
        self,
        provider: str,
        public_config: dict[str, object],
        secrets: dict[str, str],
        *,
        activate: bool = True,
    ) -> None:
        async with self.factory() as session:
            await save_provider_config(
                session,
                provider,
                public_config=public_config,
                secrets_update=secrets,
                actor_id=2001,
            )
            if activate:
                await set_active_provider(session, provider, actor_id=2001)
            await session.commit()

    async def test_migrate_payment_settings_and_idempotency(self) -> None:
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            async with self.factory() as session:
                session.add(
                    RobokassaSettings(
                        id=1,
                        shop_id="rk-shop",
                        password1_enc=encrypt_secret("rk-pass-1"),
                        password2_enc=encrypt_secret("rk-pass-2"),
                        hash_algorithm="SHA256",
                        is_test=True,
                        updated_by=2001,
                    )
                )
                await session.commit()

            await migrate_payment_settings(factory=self.factory)

            async with self.factory() as session:
                settings_row = await session.get(PaymentSettings, 1)
                self.assertIsNotNone(settings_row)
                self.assertEqual(settings_row.active_provider, "robokassa")

                rk_cfg = await session.get(PaymentProviderConfig, "robokassa")
                self.assertIsNotNone(rk_cfg)
                self.assertTrue(rk_cfg.enabled)
                self.assertEqual(
                    rk_cfg.public_config,
                    {"shop_id": "rk-shop", "hash_algorithm": "SHA256", "is_test": True},
                )
                self.assertEqual(rk_cfg.updated_by, 2001)
                self.assertNotIn("rk-pass-1", rk_cfg.secrets_enc)
                self.assertNotIn("rk-pass-2", rk_cfg.secrets_enc)
                self.assertEqual(
                    json.loads(decrypt_secret(rk_cfg.secrets_enc)),
                    {"password1": "rk-pass-1", "password2": "rk-pass-2"},
                )

                # Mutate active_provider to verify second run is a no-op.
                settings_row.active_provider = "manual"
                await session.commit()

            await migrate_payment_settings(factory=self.factory)

            async with self.factory() as session:
                self.assertEqual(await session.scalar(select(func.count()).select_from(PaymentSettings)), 1)
                self.assertEqual(await session.scalar(select(func.count()).select_from(PaymentProviderConfig)), 1)
                settings_row = await session.get(PaymentSettings, 1)
                self.assertEqual(settings_row.active_provider, "manual")

    async def test_panel_active_provider_requires_configured_provider(self) -> None:
        async with self.factory() as session:
            admin = await session.get(Staff, 2001)
            for provider in ("yookassa", "enot", "lava", "manual"):
                with self.subTest(provider=provider):
                    with self.assertRaises(HTTPException) as ctx:
                        await update_active_provider(ActiveProviderBody(provider=provider), admin, session)
                    self.assertEqual(ctx.exception.status_code, 422)

    async def test_panel_provider_secrets_encrypted_hidden_preserved_and_excluded_from_audit(self) -> None:
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            async with self.factory() as session:
                admin = await session.get(Staff, 2001)
                created = await update_provider_config(
                    "yookassa",
                    ProviderUpdateBody(
                        public_config={"shop_id": "yk-shop-1", "return_url": "https://example.com/ok"},
                        secrets={"secret_key": "live_secret_token_999"},
                    ),
                    admin,
                    session,
                )
                self.assertTrue(created["configured"])
                self.assertEqual(created["secrets_set"], {"secret_key": True})
                self.assertNotIn("live_secret_token_999", json.dumps(created))

                row = await session.get(PaymentProviderConfig, "yookassa")
                self.assertIsNotNone(row)
                self.assertTrue(row.secrets_enc)
                self.assertNotIn("live_secret_token_999", row.secrets_enc)
                self.assertEqual(
                    json.loads(decrypt_secret(row.secrets_enc)),
                    {"secret_key": "live_secret_token_999"},
                )

                overview = await get_payment_settings(admin, session)
                self.assertEqual(overview["providers"]["yookassa"]["secrets_set"], {"secret_key": True})
                self.assertEqual(
                    overview["providers"]["enot"]["secrets_set"],
                    {"api_key": False, "webhook_secret": False},
                )
                self.assertNotIn("live_secret_token_999", json.dumps(overview))

                # Updating public config with empty secret string preserves the old secret.
                updated = await update_provider_config(
                    "yookassa",
                    ProviderUpdateBody(
                        public_config={"shop_id": "yk-shop-2", "return_url": "https://example.com/next"},
                        secrets={"secret_key": ""},
                    ),
                    admin,
                    session,
                )
                self.assertEqual(updated["public_config"]["shop_id"], "yk-shop-2")
                self.assertEqual(updated["secrets_set"], {"secret_key": True})
                row = await session.get(PaymentProviderConfig, "yookassa")
                self.assertEqual(
                    json.loads(decrypt_secret(row.secrets_enc)),
                    {"secret_key": "live_secret_token_999"},
                )

                audits = list(await session.scalars(select(AuditLog).order_by(AuditLog.id.asc())))
                self.assertEqual([a.action for a in audits], ["payments.provider.update", "payments.provider.update"])
                self.assertEqual(audits[0].details["updated_secrets"], ["secret_key"])
                self.assertEqual(audits[1].details["updated_secrets"], [])
                for entry in audits:
                    self.assertNotIn("live_secret_token_999", json.dumps(entry.details))

    async def test_panel_payment_role_permissions(self) -> None:
        async with self.factory() as session:
            fin = await session.get(Staff, 2002)
            cm1 = await session.get(Staff, 2003)

            fin_perms = perms_of(fin)
            self.assertIn(Perm.PAYMENTS_APPROVE, fin_perms)
            self.assertNotIn(Perm.PAYMENTS_MANAGE, fin_perms)
            self.assertIs(await approve_perm(fin), fin)
            with self.assertRaises(HTTPException) as fin_manage_err:
                await manage_perm(fin)
            self.assertEqual(fin_manage_err.exception.status_code, 403)

            cm1_perms = perms_of(cm1)
            self.assertNotIn(Perm.PAYMENTS_APPROVE, cm1_perms)
            self.assertNotIn(Perm.PAYMENTS_MANAGE, cm1_perms)
            with self.assertRaises(HTTPException) as cm1_approve_err:
                await approve_perm(cm1)
            self.assertEqual(cm1_approve_err.exception.status_code, 403)
            with self.assertRaises(HTTPException) as cm1_manage_err:
                await manage_perm(cm1)
            self.assertEqual(cm1_manage_err.exception.status_code, 403)

    async def test_prepare_order_payment_caches_and_invalidates_urls(self) -> None:
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            await self._configure_provider(
                "yookassa",
                {"shop_id": "yk-shop", "return_url": "https://example.com/ok"},
                {"secret_key": "yk-secret"},
                activate=True,
            )
            await self._configure_provider(
                "enot",
                {"shop_id": "enot-shop", "expire_minutes": 60},
                {"api_key": "enot-api", "webhook_secret": "enot-wh"},
                activate=False,
            )
            await self._configure_provider(
                "lava",
                {"shop_id": "lava-shop", "expire_minutes": 60},
                {"secret_key": "lava-secret", "webhook_key": "lava-wh"},
                activate=False,
            )

            # 1. YooKassa caches URL across repeated prepare_order_payment calls.
            yk_http = _FakeHttpSession(
                [
                    _FakeResponse(
                        200,
                        {"id": "yk-ext-1", "confirmation": {"confirmation_url": "https://yookassa.test/pay/1"}},
                    ),
                    _FakeResponse(
                        200,
                        {"id": "yk-ext-2", "confirmation": {"confirmation_url": "https://yookassa.test/pay/2"}},
                    ),
                ]
            )
            async with self.factory() as session:
                order = await session.get(Order, 150_000_000)
                first = await prepare_order_payment(session, order, http_session=yk_http)
                self.assertEqual(first.url, "https://yookassa.test/pay/1")
                self.assertEqual(len(yk_http.calls), 1)

                cached = await prepare_order_payment(session, order, http_session=yk_http)
                self.assertEqual(cached.url, "https://yookassa.test/pay/1")
                self.assertEqual(cached.external_id, "yk-ext-1")
                self.assertEqual(len(yk_http.calls), 1)

                # 2. Updating provider config invalidates the cached URL.
                order.payment_url_created_at = datetime.now(timezone.utc) - timedelta(minutes=5)
                await save_provider_config(
                    session,
                    "yookassa",
                    public_config={"shop_id": "yk-shop-new", "return_url": "https://example.com/ok"},
                    secrets_update={},
                    actor_id=2001,
                )
                refreshed = await prepare_order_payment(session, order, http_session=yk_http)
                self.assertEqual(refreshed.url, "https://yookassa.test/pay/2")
                self.assertEqual(len(yk_http.calls), 2)

                # 3. Switching active provider to Enot creates a new Enot URL and caches it.
                enot_http = _FakeHttpSession(
                    [_FakeResponse(200, {"data": {"id": "enot-ext-1", "url": "https://enot.test/pay/1"}})]
                )
                await set_active_provider(session, "enot", actor_id=2001)
                enot_instr = await prepare_order_payment(session, order, http_session=enot_http)
                self.assertEqual(enot_instr.provider, "enot")
                self.assertEqual(enot_instr.url, "https://enot.test/pay/1")
                self.assertEqual(len(enot_http.calls), 1)
                enot_cached = await prepare_order_payment(session, order, http_session=enot_http)
                self.assertEqual(enot_cached.url, "https://enot.test/pay/1")
                self.assertEqual(len(enot_http.calls), 1)

                # 4. Switching active provider to Lava creates a new Lava URL and caches it.
                lava_http = _FakeHttpSession(
                    [_FakeResponse(200, {"data": {"id": "lava-ext-1", "url": "https://lava.test/pay/1"}})]
                )
                await set_active_provider(session, "lava", actor_id=2001)
                lava_instr = await prepare_order_payment(session, order, http_session=lava_http)
                self.assertEqual(lava_instr.provider, "lava")
                self.assertEqual(lava_instr.url, "https://lava.test/pay/1")
                self.assertEqual(len(lava_http.calls), 1)
                lava_cached = await prepare_order_payment(session, order, http_session=lava_http)
                self.assertEqual(lava_cached.url, "https://lava.test/pay/1")
                self.assertEqual(len(lava_http.calls), 1)

    async def test_yookassa_create_and_webhook_lifecycle(self) -> None:
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            await self._configure_provider(
                "yookassa",
                {"shop_id": "yk-shop", "return_url": "https://example.com/return"},
                {"secret_key": "yk-secret"},
            )

            # 1. Creation request to POST /v3/payments.
            create_http = _FakeHttpSession(
                [
                    _FakeResponse(
                        200,
                        {"id": "yk-pay-1", "confirmation": {"confirmation_url": "https://yookassa.test/c/1"}},
                    )
                ]
            )
            async with self.factory() as session:
                order = await session.get(Order, 150_000_000)
                instr = await prepare_order_payment(session, order, http_session=create_http)
                await session.commit()

            self.assertEqual(instr.url, "https://yookassa.test/c/1")
            self.assertEqual(instr.external_id, "yk-pay-1")
            method, url, kwargs = create_http.calls[0]
            self.assertEqual(method, "POST")
            self.assertEqual(url, "https://api.yookassa.ru/v3/payments")
            self.assertIn("Idempotence-Key", kwargs["headers"])
            self.assertEqual(kwargs["json"]["amount"], {"value": "100.00", "currency": "RUB"})
            self.assertEqual(kwargs["json"]["metadata"], {"order_id": "150000000", "kind": "order"})

            # Direct adapter check for untrusted IP -> WebhookVerificationError.
            adapter = YooKassaProvider()
            async with self.factory() as session:
                from app.services.payments.config import load_provider_config

                cfg = await load_provider_config(session, "yookassa")
            with self.assertRaises(WebhookVerificationError):
                await adapter.verify_and_parse_webhook(
                    headers={},
                    query={},
                    raw_body=b"{}",
                    form_data=None,
                    client_ip="203.0.113.50",
                    config=cfg,
                )

            # 2. HTTP webhook tests via TestClient.
            async with self.factory() as session:
                session.add(
                    Order(
                        id=150_000_001,
                        user_id=1001,
                        type="personal",
                        status=OrderStatus.CANCELLED.value,
                        title="Cancelled order",
                        price=250,
                        payment_provider="yookassa",
                        external_payment_id="yk-pay-cancel",
                    )
                )
                await session.commit()

            verify_http = _FakeHttpSession(
                [
                    _FakeResponse(
                        200,
                        {
                            "id": "yk-pay-1",
                            "status": "succeeded",
                            "amount": {"value": "100.00", "currency": "RUB"},
                            "metadata": {"order_id": "150000000", "kind": "order"},
                        },
                    ),
                    _FakeResponse(
                        200,
                        {
                            "id": "yk-pay-1",
                            "status": "succeeded",
                            "amount": {"value": "100.00", "currency": "RUB"},
                            "metadata": {"order_id": "150000000", "kind": "order"},
                        },
                    ),
                    _FakeResponse(
                        200,
                        {
                            "id": "yk-pay-cancel",
                            "status": "succeeded",
                            "amount": {"value": "250.00", "currency": "RUB"},
                            "metadata": {"order_id": "150000001", "kind": "order"},
                        },
                    ),
                ]
            )
            app = create_web_application()
            with (
                patch("app.services.payments.webhooks.session_factory", self.factory),
                patch("app.services.payments.providers.yookassa._http_session", side_effect=lambda _: _FakeSessionCtx(verify_http)),
            ):
                async with TestClient(TestServer(app)) as client:
                    # Untrusted IP -> 403.
                    bad_resp = await client.post(
                        "/payments/yookassa/webhook",
                        json={"event": "payment.succeeded", "object": {"id": "yk-pay-1"}},
                        headers={"X-Forwarded-For": "203.0.113.50"},
                    )
                    self.assertEqual(bad_resp.status, 403)

                    # Trusted YooKassa IP -> 200 + GET verification + order paid.
                    ok_resp = await client.post(
                        "/payments/yookassa/webhook",
                        json={"event": "payment.succeeded", "object": {"id": "yk-pay-1"}},
                        headers={"X-Forwarded-For": "185.71.76.5"},
                    )
                    self.assertEqual(ok_resp.status, 200)
                    self.assertEqual(await ok_resp.json(), {"ok": True})

                    # Duplicate webhook -> 200, idempotent.
                    dup_resp = await client.post(
                        "/payments/yookassa/webhook",
                        json={"event": "payment.succeeded", "object": {"id": "yk-pay-1"}},
                        headers={"X-Forwarded-For": "185.71.76.5"},
                    )
                    self.assertEqual(dup_resp.status, 200)

                    # Cancelled order -> refund_pending.
                    cancel_resp = await client.post(
                        "/payments/yookassa/webhook",
                        json={"event": "payment.succeeded", "object": {"id": "yk-pay-cancel"}},
                        headers={"X-Forwarded-For": "185.71.76.5"},
                    )
                    self.assertEqual(cancel_resp.status, 200)

            self.assertEqual(
                [(m, u) for m, u, _ in verify_http.calls],
                [
                    ("GET", "https://api.yookassa.ru/v3/payments/yk-pay-1"),
                    ("GET", "https://api.yookassa.ru/v3/payments/yk-pay-1"),
                    ("GET", "https://api.yookassa.ru/v3/payments/yk-pay-cancel"),
                ],
            )
            async with self.factory() as session:
                paid_order = await session.get(Order, 150_000_000)
                self.assertEqual(paid_order.status, OrderStatus.APPROVED.value)
                self.assertEqual(paid_order.paid_amount, 100)
                self.assertIsNotNone(paid_order.paid_at)
                self.assertEqual(paid_order.payment_provider, "yookassa")
                self.assertEqual(paid_order.external_payment_id, "yk-pay-1")

                approvals = list(
                    await session.scalars(select(SupportOutbox).where(SupportOutbox.kind == "approval"))
                )
                self.assertEqual(len(approvals), 1)
                inbox_ok = await session.scalar(
                    select(SupportInbox).where(SupportInbox.external_id == "payment:yookassa:150000000")
                )
                self.assertIsNotNone(inbox_ok)

                cancelled_order = await session.get(Order, 150_000_001)
                self.assertEqual(cancelled_order.status, OrderStatus.REFUND_PENDING.value)
                refund_outbox = await session.scalar(
                    select(SupportOutbox).where(
                        SupportOutbox.order_id == 150_000_001,
                        SupportOutbox.kind == "status:refund_pending",
                    )
                )
                self.assertIsNotNone(refund_outbox)

    async def test_tybee_pay_recovers_link_and_settles_callback_once(self) -> None:
        order_id = 150_000_000
        link = _tybee_paylink("order", order_id, 10_000)
        missing = _FakeResponse(404, {"ok": False, "error": "not_found"})
        http = _FakeHttpSession([
            missing, _FakeResponse(502, {"ok": False}), missing,
            _FakeResponse(200, {"ok": True, "paylink": link}),
        ])
        with (
            patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS),
            patch("app.services.payments.providers.tybee_pay.get_settings", return_value=_SECRET_SETTINGS),
            patch("app.services.payments.webhooks.session_factory", self.factory),
        ):
            await self._configure_provider(
                "tybee_pay", {"callback_url": "https://panel.example/payments/tybee_pay/webhook"},
                {"api_key": _TYBEE_API_KEY},
            )
            async with self.factory() as session:
                order = await session.get(Order, order_id)
                self.assertIsNone(await prepare_order_payment(session, order, http_session=http))
                await session.rollback()
            async with self.factory() as session:
                order = await session.get(Order, order_id)
                instruction = await prepare_order_payment(session, order, http_session=http)
                self.assertEqual(instruction.url, link["url"])
                self.assertEqual(instruction.external_id, link["code"])
                self.assertEqual(await prepare_order_payment(session, order, http_session=http), instruction)
                await session.commit()
            self.assertEqual([method for method, _, _ in http.calls], ["GET", "POST", "GET", "GET"])
            payload = http.calls[1][2]["json"]
            self.assertEqual(payload["code"], link["code"])
            self.assertEqual(payload["amount_kop"], 10_000)
            self.assertEqual(payload["callback_url"], "https://panel.example/payments/tybee_pay/webhook")

            async with TestClient(TestServer(create_web_application())) as client:
                endpoint = "/payments/tybee_pay/webhook"
                paid = {**link, "status": "paid"}
                body, headers = _tybee_callback(paid)
                self.assertEqual((await client.post(endpoint, data=body + b" ", headers=headers)).status, 403)
                wrong_body, wrong_headers = _tybee_callback({**paid, "amount_kop": 11_000})
                self.assertEqual((await client.post(endpoint, data=wrong_body, headers=wrong_headers)).status, 409)
                for _ in range(2):
                    response = await client.post(endpoint, data=body, headers=headers)
                    self.assertEqual(response.status, 200)
            async with self.factory() as session:
                order = await session.get(Order, order_id)
                self.assertEqual(order.status, OrderStatus.APPROVED.value)
                self.assertEqual(order.paid_amount, 100)
                self.assertEqual((await session.get(TybeePayLink, link["code"])).status, "paid")
                approvals = await session.scalar(select(func.count(SupportOutbox.id)).where(SupportOutbox.kind == "approval"))
                self.assertEqual(approvals, 1)

    async def test_tybee_pay_cancel_and_payment_winning_cancel_race(self) -> None:
        for index, paid_during_cancel in enumerate((False, True)):
            order_id = 150_000_000 + index
            link = _tybee_paylink("order", order_id, 10_000)
            with self.subTest(paid_during_cancel=paid_during_cancel), patch(
                "app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS,
            ):
                await self._configure_provider(
                    "tybee_pay", {"callback_url": "https://panel.example/payments/tybee_pay/webhook"},
                    {"api_key": _TYBEE_API_KEY},
                )
                remote = {**link, "status": "paid" if paid_during_cancel else "canceled"}
                http = _FakeHttpSession([
                    _FakeResponse(200, {"ok": True, "paylink": link}),
                    _FakeResponse(400 if paid_during_cancel else 200, {"ok": not paid_during_cancel}),
                    _FakeResponse(200, {"ok": True, "paylink": remote}),
                ])
                async with self.factory() as session:
                    order = await session.get(Order, order_id)
                    if order is None:
                        session.add(Order(id=order_id, user_id=1001, type="personal", status="awaiting_payment", price=100))
                    thread = await session.scalar(select(SupportThread).where(SupportThread.user_id == 1001))
                    if thread is None:
                        thread = SupportThread(user_id=1001, channel="telegram")
                        session.add(thread)
                    session.add(TybeePayLink(code=link["code"], url=link["url"], amount_kop=10_000, order_id=order_id))
                    await session.flush()
                    staff = await session.get(Staff, 2001)
                    await change_order_status(session, thread, staff, order_id, "cancelled")
                    await session.commit()
                with (
                    patch("app.services.payments.tybee_pay.session_factory", self.factory),
                    patch("app.services.payments.tybee_pay.aiohttp.ClientSession", return_value=_FakeSessionCtx(http)),
                ):
                    await reconcile_due_tybee_links()
                async with self.factory() as session:
                    self.assertEqual((await session.get(TybeePayLink, link["code"])).status, remote["status"])
                    order = await session.get(Order, order_id)
                    self.assertEqual(order.status, "refund_pending" if paid_during_cancel else "cancelled")
                self.assertEqual([method for method, _, _ in http.calls], ["GET", "POST", "GET"])
                self.assertTrue(http.calls[1][1].endswith(f"/{link['code']}/cancel"))

    async def test_tybee_pay_reissues_canceled_link_and_records_a_late_duplicate(self) -> None:
        order_id = 150_000_000
        old = _tybee_paylink("order", order_id, 10_000, "canceled")
        new = _tybee_paylink("order", order_id, 10_000, attempt=2)
        http = _FakeHttpSession([
            _FakeResponse(404, {"ok": False, "error": "not_found"}),
            _FakeResponse(201, {"ok": True, "paylink": new}),
        ])
        with (
            patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS),
            patch("app.services.payments.providers.tybee_pay.get_settings", return_value=_SECRET_SETTINGS),
            patch("app.services.payments.webhooks.session_factory", self.factory),
        ):
            await self._configure_provider(
                "tybee_pay", {"callback_url": "https://panel.example/payments/tybee_pay/webhook"},
                {"api_key": _TYBEE_API_KEY},
            )
            async with self.factory() as session:
                session.add(TybeePayLink(
                    code=old["code"], order_id=order_id, amount_kop=10_000, url=old["url"], status="canceled",
                ))
                await session.flush()
                order = await session.get(Order, order_id)
                instruction = await prepare_order_payment(session, order, http_session=http)
                self.assertEqual(instruction.external_id, new["code"])
                self.assertEqual(await prepare_order_payment(session, order, http_session=http), instruction)
                await session.commit()
            self.assertEqual(http.calls[1][2]["json"]["comment"], f"tybee-pay:order:{order_id}:2")
            async with TestClient(TestServer(create_web_application())) as client:
                for link in (new, old, old):
                    body, headers = _tybee_callback({**link, "status": "paid"})
                    response = await client.post("/payments/tybee_pay/webhook", data=body, headers=headers)
                    self.assertEqual(response.status, 200)
            async with self.factory() as session:
                order = await session.get(Order, order_id)
                self.assertEqual(order.external_payment_id, new["code"])
                self.assertEqual((await session.get(TybeePayLink, old["code"])).status, "paid")
                self.assertEqual(await session.scalar(
                    select(func.count()).select_from(SupportInbox).where(SupportInbox.kind == "payment_after_cancel")
                ), 1)
                self.assertEqual(await session.scalar(
                    select(func.count()).select_from(SupportOutbox).where(SupportOutbox.kind == "approval")
                ), 1)

    async def test_tybee_pay_switch_preserves_and_reconciles_previous_provider(self) -> None:
        order_id = 150_000_000
        active = _tybee_paylink("order", order_id, 10_000)
        with (
            patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS),
            patch("app.services.payments.providers.tybee_pay.get_settings", return_value=_SECRET_SETTINGS),
            patch("app.services.payments.webhooks.session_factory", self.factory),
        ):
            await self._configure_provider(
                "tybee_pay", {"callback_url": "https://panel.example/payments/tybee_pay/webhook"},
                {"api_key": _TYBEE_API_KEY},
            )
            async with self.factory() as session:
                order = await session.get(Order, order_id)
                order.payment_provider = "yookassa"
                order.external_payment_id = "previous-id"
                order.payment_url = "https://checkout.example/previous-id"
                http = _FakeHttpSession([_FakeResponse(200, {"ok": True, "paylink": active})])
                self.assertIsNotNone(await prepare_order_payment(session, order, http_session=http))
                await session.commit()
            async with TestClient(TestServer(create_web_application())) as client:
                body, headers = _tybee_callback({**active, "status": "paid"})
                response = await client.post("/payments/tybee_pay/webhook", data=body, headers=headers)
                self.assertEqual(response.status, 200)
            for _ in range(2):
                async with self.factory() as session:
                    self.assertEqual(await resolve_target_by_external_id(session, "yookassa", "previous-id"), ("order", order_id))
                    result = await finalize_order_payment(
                        session, order_id, Decimal(100), provider="yookassa", external_id="previous-id",
                    )
                    self.assertEqual(result.status, "already_paid")
                    await session.commit()
            async with self.factory() as session:
                order = await session.get(Order, order_id)
                self.assertEqual(order.payment_provider, "tybee_pay")
                self.assertEqual(await session.scalar(
                    select(func.count()).select_from(SupportInbox).where(SupportInbox.kind == "payment_after_cancel")
                ), 1)

    async def test_tybee_pay_rotation_requires_api_confirmation_for_previous_key(self) -> None:
        callback = {"callback_url": "https://panel.example/payments/tybee_pay/webhook"}
        new_key = "typ_test_fixture_rotated_key"
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            await self._configure_provider("tybee_pay", callback, {"api_key": _TYBEE_API_KEY})
            await self._configure_provider("tybee_pay", callback, {"api_key": new_key})
            await self._configure_provider("tybee_pay", callback, {})
            async with self.factory() as session:
                cfg = await load_provider_config(session, "tybee_pay")
                self.assertEqual(cfg.secrets["previous_api_key"], _TYBEE_API_KEY)
                payload = (await get_payment_settings(None, session))["providers"]["tybee_pay"]
                self.assertEqual(payload["secrets_set"], {"api_key": True})
        paid = _tybee_paylink("order", 150_000_000, 10_000, "paid")
        body, headers = _tybee_callback(paid)
        http = _FakeHttpSession([_FakeResponse(200, {"ok": True, "paylink": paid})])
        event = await TybeePayProvider().verify_and_parse_webhook(
            headers=headers, query={}, raw_body=body, form_data=None, client_ip=None, config=cfg, http_session=http,
        )
        self.assertEqual(event.external_id, paid["code"])
        self.assertEqual(http.calls[0][2]["headers"]["Authorization"], f"Bearer {new_key}")
        unpaid = _FakeHttpSession([_FakeResponse(200, {"ok": True, "paylink": {**paid, "status": "active"}})])
        with self.assertRaises(PaymentProviderError):
            await TybeePayProvider().verify_and_parse_webhook(
                headers=headers, query={}, raw_body=body, form_data=None, client_ip=None, config=cfg, http_session=unpaid,
            )
        expired = {**cfg.secrets, "previous_api_key_until": "1"}
        with self.assertRaises(WebhookVerificationError):
            await TybeePayProvider().verify_and_parse_webhook(
                headers=headers, query={}, raw_body=body, form_data=None, client_ip=None,
                config=ProviderRuntimeConfig("tybee_pay", True, callback, expired), http_session=http,
            )

    async def test_tybee_pay_webhook_recovers_missing_local_link(self) -> None:
        order_id = 150_000_000
        paylink = _tybee_paylink("order", order_id, 10_000, "paid")
        paylink["comment"] = f"tybee-pay:order:{order_id}"
        with (
            patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS),
            patch("app.services.payments.providers.tybee_pay.get_settings", return_value=_SECRET_SETTINGS),
            patch("app.services.payments.webhooks.session_factory", self.factory),
        ):
            await self._configure_provider(
                "tybee_pay", {"callback_url": "https://panel.example/payments/tybee_pay/webhook"},
                {"api_key": _TYBEE_API_KEY},
            )
            async with TestClient(TestServer(create_web_application())) as client:
                wrong_body, wrong_headers = _tybee_callback({**paylink, "comment": "tybee-pay:order:101"})
                self.assertEqual((await client.post("/payments/tybee_pay/webhook", data=wrong_body, headers=wrong_headers)).status, 503)
                body, headers = _tybee_callback(paylink)
                self.assertEqual((await client.post("/payments/tybee_pay/webhook", data=body, headers=headers)).status, 200)
            async with self.factory() as session:
                order = await session.get(Order, order_id)
                self.assertEqual(order.status, OrderStatus.APPROVED.value)
                link = await session.get(TybeePayLink, paylink["code"])
                self.assertEqual(link.status, "paid")

    async def test_tybee_pay_unban_through_status_query_after_provider_switch(self) -> None:
        payment_id = 2_000_000_101
        link = _tybee_paylink("unban", payment_id, 5_000)
        with (
            patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS),
            patch("app.services.payments.providers.tybee_pay.get_settings", return_value=_SECRET_SETTINGS),
        ):
            await self._configure_provider(
                "tybee_pay", {"callback_url": "https://panel.example/payments/tybee_pay/webhook"},
                {"api_key": _TYBEE_API_KEY},
            )
            async with self.factory() as session:
                user = await session.get(User, 1001)
                user.is_banned = True
                session.add(RobokassaPayment(id=payment_id, user_id=user.id, amount=50, status="pending"))
                await session.commit()
            http = _FakeHttpSession([_FakeResponse(200, {"ok": True, "paylink": link})])
            async with self.factory() as session:
                user = await session.get(User, 1001)
                payment, instruction = await prepare_unban_payment(session, user, description="Разбан", http_session=http)
                self.assertEqual(payment.id, payment_id)
                self.assertEqual(instruction.url, link["url"])
                await session.commit()
            await self._configure_provider("manual", {"requisites": "Банк 1234"}, {})
            http = _FakeHttpSession([_FakeResponse(200, {"ok": True, "paylink": {**link, "status": "paid"}})])
            async with self.factory() as session:
                user = await session.get(User, 1001)
                payment, instruction = await prepare_unban_payment(session, user, description="Разбан", http_session=http)
                self.assertEqual(instruction.url, link["url"])
                self.assertEqual(await check_tybee_payment(session, payment, http), "paid")
                self.assertEqual(await check_tybee_payment(session, payment, http), "paid")
                self.assertEqual(payment.status, "paid")
                self.assertFalse(user.is_banned)
                await session.commit()
            self.assertEqual(len(http.calls), 1)

    async def test_enot_create_and_webhooks(self) -> None:
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            await self._configure_provider(
                "enot",
                {"shop_id": "enot-shop", "expire_minutes": 60},
                {"api_key": "enot-api-key", "webhook_secret": "enot-wh-secret"},
            )

            create_http = _FakeHttpSession(
                [_FakeResponse(200, {"data": {"id": "enot-inv-1", "url": "https://enot.io/pay/1"}})]
            )
            async with self.factory() as session:
                order = await session.get(Order, 150_000_000)
                (await session.get(User, 1001)).is_banned = True
                session.add(RobokassaPayment(id=order.id, user_id=1001, amount=100))
                instr = await prepare_order_payment(session, order, http_session=create_http)
                await session.commit()

            self.assertEqual(instr.url, "https://enot.io/pay/1")
            self.assertEqual(instr.external_id, "enot-inv-1")
            method, url, kwargs = create_http.calls[0]
            self.assertEqual(method, "POST")
            self.assertEqual(url, "https://api.enot.io/invoice/create")
            self.assertEqual(kwargs["headers"]["x-api-key"], "enot-api-key")
            sent_order_id = kwargs["json"]["order_id"]
            self.assertTrue(sent_order_id.startswith("150000000-order-"))

            app = create_web_application()
            with patch("app.services.payments.webhooks.session_factory", self.factory):
                async with TestClient(TestServer(app)) as client:
                    expired_payload = {
                        "invoice_id": "enot-inv-1",
                        "status": "expired",
                        "amount": "100.00",
                        "currency": "RUB",
                        "order_id": sent_order_id,
                        "type": 1,
                    }
                    bad_sig = await client.post(
                        "/payments/enot/webhook",
                        data=json.dumps(expired_payload),
                        headers={
                            "Content-Type": "application/json",
                            "x-api-sha256-signature": "bad-signature",
                        },
                    )
                    self.assertEqual(bad_sig.status, 403)
                    self.assertEqual(await bad_sig.text(), "Payment webhook verification failed")

                    expired_resp = await client.post(
                        "/payments/enot/webhook",
                        data=json.dumps(expired_payload),
                        headers={
                            "Content-Type": "application/json",
                            "x-api-sha256-signature": _sign_enot(expired_payload, "enot-wh-secret"),
                        },
                    )
                    self.assertEqual(expired_resp.status, 200)

                    async with self.factory() as session:
                        order = await session.get(Order, 150_000_000)
                        self.assertEqual(order.status, OrderStatus.AWAITING_PAYMENT.value)

                    success_payload = {
                        "invoice_id": "enot-inv-1",
                        "status": "success",
                        "amount": "100.00",
                        "currency": "RUB",
                        "order_id": sent_order_id,
                        "type": 1,
                    }
                    for changes, status in (
                        ({"order_id": sent_order_id.replace("-order-", "-unban-")}, 409),
                        ({"order_id": sent_order_id.replace("150000000-", "150000001-")}, 409),
                        ({"invoice_id": "unregistered-invoice"}, 404),
                    ):
                        mismatched = {**success_payload, **changes}
                        response = await client.post(
                            "/payments/enot/webhook",
                            data=json.dumps(mismatched),
                            headers={
                                "Content-Type": "application/json",
                                "x-api-sha256-signature": _sign_enot(mismatched, "enot-wh-secret"),
                            },
                        )
                        self.assertEqual(response.status, status)
                    async with self.factory() as session:
                        self.assertEqual((await session.get(Order, 150_000_000)).status, "awaiting_payment")

                    ok_resp = await client.post(
                        "/payments/enot/webhook",
                        data=json.dumps(success_payload),
                        headers={
                            "Content-Type": "application/json",
                            "x-api-sha256-signature": _sign_enot(success_payload, "enot-wh-secret"),
                        },
                    )
                    self.assertEqual(ok_resp.status, 200)
                    self.assertEqual(await ok_resp.json(), {"ok": True})

            async with self.factory() as session:
                order = await session.get(Order, 150_000_000)
                self.assertEqual(order.status, OrderStatus.APPROVED.value)
                self.assertEqual(order.paid_amount, 100)
                self.assertEqual(order.payment_provider, "enot")
                self.assertEqual((await session.get(RobokassaPayment, order.id)).status, "pending")
                self.assertTrue((await session.get(User, 1001)).is_banned)

    async def test_lava_create_and_webhooks(self) -> None:
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            await self._configure_provider(
                "lava",
                {"shop_id": "lava-shop", "expire_minutes": 60},
                {"secret_key": "lava-secret-key", "webhook_key": "lava-webhook-key"},
            )

            create_http = _FakeHttpSession(
                [_FakeResponse(200, {"data": {"id": "lava-inv-1", "url": "https://lava.ru/pay/1"}})]
            )
            async with self.factory() as session:
                order = await session.get(Order, 150_000_000)
                instr = await prepare_order_payment(session, order, http_session=create_http)
                await session.commit()

            self.assertEqual(instr.url, "https://lava.ru/pay/1")
            method, url, kwargs = create_http.calls[0]
            self.assertEqual(method, "POST")
            self.assertEqual(url, "https://api.lava.ru/business/invoice/create")
            raw_sent = kwargs["data"]
            self.assertEqual(kwargs["headers"]["Signature"], _sign_lava(raw_sent, "lava-secret-key"))
            sent_order_id = json.loads(raw_sent)["orderId"]
            self.assertTrue(sent_order_id.startswith("150000000-order-"))

            app = create_web_application()
            with patch("app.services.payments.webhooks.session_factory", self.factory):
                async with TestClient(TestServer(app)) as client:
                    payload = {
                        "invoice_id": "lava-inv-1",
                        "status": "success",
                        "amount": "100.00",
                        "order_id": sent_order_id,
                    }
                    raw_wh = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

                    bad_resp = await client.post(
                        "/payments/lava/webhook",
                        data=raw_wh,
                        headers={"Content-Type": "application/json", "Signature": "invalid-sig"},
                    )
                    self.assertEqual(bad_resp.status, 403)

                    async with self.factory() as session:
                        order = await session.get(Order, 150_000_000)
                        self.assertEqual(order.status, OrderStatus.AWAITING_PAYMENT.value)

                    ok_resp = await client.post(
                        "/payments/lava/webhook",
                        data=raw_wh,
                        headers={
                            "Content-Type": "application/json",
                            "Signature": _sign_lava(raw_wh, "lava-webhook-key"),
                        },
                    )
                    self.assertEqual(ok_resp.status, 200)
                    self.assertEqual(await ok_resp.json(), {"ok": True})

            async with self.factory() as session:
                order = await session.get(Order, 150_000_000)
                self.assertEqual(order.status, OrderStatus.APPROVED.value)
                self.assertEqual(order.paid_amount, 100)
                self.assertEqual(order.payment_provider, "lava")

    async def test_manual_order_prepare_approve_idempotent_and_reject(self) -> None:
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            await self._configure_provider(
                "manual",
                {
                    "requisites": "2200 7000 0000 1234",
                    "instruction": "Укажите номер заказа в комментарии",
                    "require_receipt": True,
                },
                {},
                activate=True,
            )

        async with self.factory() as session:
            session.add(SupportThread(user_id=1001, assigned_to=2003, status="open"))
            order_approve = await session.get(Order, 150_000_000)
            instr = await prepare_order_payment(session, order_approve)
            self.assertIsNotNone(instr)
            self.assertEqual(instr.mode, "manual")
            self.assertEqual(instr.requisites, "2200 7000 0000 1234")
            self.assertEqual(instr.instruction, "Укажите номер заказа в комментарии")
            self.assertTrue(instr.require_receipt)
            self.assertEqual(order_approve.payment_provider, "manual")

            order_approve.status = OrderStatus.PAYMENT_REVIEW.value
            order_approve.payment_proof_attachment_id = 77
            order_reject = Order(
                id=150_000_002,
                user_id=1001,
                type="personal",
                status=OrderStatus.PAYMENT_REVIEW.value,
                title="Order reject",
                price=300,
                payment_provider="manual",
                payment_proof_attachment_id=88,
            )
            session.add(order_reject)
            await session.commit()

        with (
            patch("panel.routes.payments.support_events.publish"),
            patch("app.finance.payroll.credit_order_paid", wraps=payroll.credit_order_paid) as credit_spy,
        ):
            async with self.factory() as session:
                fin = await session.get(Staff, 2002)
                res1 = await approve_manual_order(150_000_000, me=fin, session=session)
                self.assertEqual(res1, {"ok": True, "status": "paid", "order_status": "approved"})
                self.assertEqual(credit_spy.await_count, 1)

            # Repeated approve is idempotent (separate request session, as in FastAPI get_session).
            async with self.factory() as session:
                fin = await session.get(Staff, 2002)
                res2 = await approve_manual_order(150_000_000, me=fin, session=session)
                self.assertEqual(res2, {"ok": True, "status": "already_paid", "order_status": "approved"})
                self.assertEqual(credit_spy.await_count, 1)

            async with self.factory() as session:
                fin = await session.get(Staff, 2002)
                rej = await reject_manual_order(
                    150_000_002,
                    body=RejectBody(reason="Нечитаемый чек", target_status="awaiting_payment"),
                    me=fin,
                    session=session,
                )
                self.assertEqual(rej, {"ok": True, "order_status": "awaiting_payment"})

        async with self.factory() as session:
            approved = await session.get(Order, 150_000_000)
            self.assertEqual(approved.status, OrderStatus.APPROVED.value)
            self.assertIsNotNone(approved.paid_at)
            self.assertEqual(approved.paid_amount, 100)
            self.assertEqual(approved.payment_approved_by, 2002)

            bonuses = list(
                await session.scalars(
                    select(FinanceOperation).where(
                        FinanceOperation.staff_id == 2003,
                        FinanceOperation.kind == "bonus",
                    )
                )
            )
            self.assertEqual(len(bonuses), 1)
            self.assertIn("[auto:order:150000000]", bonuses[0].comment)

            approval_outboxes = list(
                await session.scalars(
                    select(SupportOutbox).where(
                        SupportOutbox.order_id == 150_000_000,
                        SupportOutbox.kind == "approval",
                    )
                )
            )
            self.assertEqual(len(approval_outboxes), 1)

            rejected = await session.get(Order, 150_000_002)
            self.assertEqual(rejected.status, OrderStatus.AWAITING_PAYMENT.value)
            self.assertIsNone(rejected.payment_proof_attachment_id)
            rejected_outbox = await session.scalar(
                select(SupportOutbox).where(
                    SupportOutbox.order_id == 150_000_002,
                    SupportOutbox.kind == "payment_rejected",
                )
            )
            self.assertIsNotNone(rejected_outbox)
            self.assertEqual(rejected_outbox.body, "Нечитаемый чек")

            audits = list(await session.scalars(select(AuditLog).order_by(AuditLog.id.asc())))
            self.assertEqual(
                [a.action for a in audits],
                ["payments.manual.approve", "payments.manual.reject"],
            )

    async def test_manual_unban_ban_guard_approve_and_reject(self) -> None:
        # 1. Ban guard rules for manual unban callbacks and receipt uploads.
        uc_receipt = UserCover(user_id=1001, cover_id=1, state=UserState.AWAIT_UNBAN_RECEIPT.value)
        uc_menu = UserCover(user_id=1001, cover_id=1, state=UserState.MENU.value)

        self.assertTrue(_allowed_while_banned(CallbackQuery.model_construct(data="unban:manual_sent:555"), uc_menu))
        self.assertTrue(_allowed_while_banned(Message.model_construct(text=None, photo=[]), uc_receipt))
        self.assertFalse(_allowed_while_banned(Message.model_construct(text="/start"), uc_receipt))
        self.assertFalse(_allowed_while_banned(Message.model_construct(text="hello"), uc_menu))

        # 2. Approve from "review" unbans user; reject returns payment to "pending".
        async with self.factory() as session:
            user = await session.get(User, 1001)
            user.is_banned = True
            p_approve = RobokassaPayment(
                id=2_000_000_001,
                user_id=1001,
                amount=500,
                status="review",
                provider="manual",
                proof_attachment_id=11,
            )
            p_reject = RobokassaPayment(
                id=2_000_000_002,
                user_id=1001,
                amount=500,
                status="review",
                provider="manual",
                proof_attachment_id=22,
            )
            session.add_all([p_approve, p_reject])
            await session.commit()

        with patch("panel.routes.payments.support_events.publish"):
            async with self.factory() as session:
                fin = await session.get(Staff, 2002)
                rej = await reject_manual_unban(
                    2_000_000_002,
                    body=UnbanRejectBody(reason="Неверная сумма"),
                    me=fin,
                    session=session,
                )
                self.assertEqual(rej, {"ok": True, "payment_status": "pending"})

            async with self.factory() as session:
                rejected_row = await session.get(RobokassaPayment, 2_000_000_002)
                self.assertEqual(rejected_row.status, "pending")
                self.assertIsNone(rejected_row.proof_attachment_id)
                self.assertTrue((await session.get(User, 1001)).is_banned)

            async with self.factory() as session:
                fin = await session.get(Staff, 2002)
                app_res = await approve_manual_unban(2_000_000_001, me=fin, session=session)
                self.assertEqual(app_res, {"ok": True, "status": "paid", "payment_status": "paid"})

        async with self.factory() as session:
            approved_row = await session.get(RobokassaPayment, 2_000_000_001)
            self.assertEqual(approved_row.status, "paid")
            self.assertEqual(approved_row.approved_by, 2002)
            self.assertFalse((await session.get(User, 1001)).is_banned)
            unbanned_outbox = await session.scalar(
                select(SupportOutbox).where(SupportOutbox.kind == "unbanned")
            )
            self.assertIsNotNone(unbanned_outbox)

    async def test_enot_test_connection_uses_path_shop_id(self) -> None:
        http = _FakeHttpSession([_FakeResponse(200, {"data": []})])
        cfg = ProviderRuntimeConfig(
            provider="enot",
            enabled=True,
            public={"shop_id": "enot shop/1", "expire_minutes": 60},
            secrets={"api_key": "k", "webhook_secret": "s"},
        )
        res = await EnotProvider().test_connection(cfg, http_session=http)
        self.assertTrue(res.ok)
        self.assertEqual(
            http.calls[0][:2],
            ("GET", "https://api.enot.io/shops/enot%20shop%2F1/payment-tariffs"),
        )

    async def test_lava_create_sorts_keys_and_webhook_accepts_canonical_variants(self) -> None:
        adapter = LavaProvider()
        cfg = ProviderRuntimeConfig(
            provider="lava",
            enabled=True,
            public={
                "shop_id": "lava-shop",
                "expire_minutes": 60,
                "success_url": "https://example.com/ok",
            },
            secrets={"secret_key": "sec", "webhook_key": "whk"},
        )
        http = _FakeHttpSession(
            [_FakeResponse(200, {"data": {"id": "inv-1", "url": "https://lava.ru/p/1"}})]
        )
        await adapter.create_payment(
            invoice_id=42, amount=150, description="Тест", kind="order", config=cfg, http_session=http
        )
        raw_sent = http.calls[0][2]["data"]
        parsed = json.loads(raw_sent.decode("utf-8"))
        expected_sorted = json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.assertEqual(raw_sent, expected_sorted)
        self.assertEqual(http.calls[0][2]["headers"]["Signature"], _sign_lava(expected_sorted, "sec"))

        # Webhook signed with ensure_ascii=True + \/ escaping and extra whitespace in raw body.
        wh_payload = {
            "status": "success",
            "invoice_id": "inv-1",
            "amount": "150.00",
            "order_id": "42",
            "custom_url": "https://example.com/cb",
            "comment": "Оплата",
        }
        canonical_escaped = (
            json.dumps(wh_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            .replace("/", r"\/")
            .encode("utf-8")
        )
        raw_pretty = json.dumps(wh_payload, ensure_ascii=False, indent=2).encode("utf-8")
        event = await adapter.verify_and_parse_webhook(
            headers={"Authorization": _sign_lava(canonical_escaped, "whk")},
            query={},
            raw_body=raw_pretty,
            form_data=None,
            client_ip="127.0.0.1",
            config=cfg,
        )
        self.assertEqual(event.status, "succeeded")
        self.assertEqual(event.target_id, 42)

    async def test_robokassa_legacy_passwords_preserved_on_first_save_without_migration(self) -> None:
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            async with self.factory() as session:
                session.add(
                    RobokassaSettings(
                        id=1,
                        shop_id="legacy-shop",
                        password1_enc=encrypt_secret("legacy-p1"),
                        password2_enc=encrypt_secret("legacy-p2"),
                        hash_algorithm="MD5",
                        is_test=False,
                        updated_by=2001,
                    )
                )
                await session.commit()

            async with self.factory() as session:
                admin = await session.get(Staff, 2001)
                updated = await update_provider_config(
                    "robokassa",
                    ProviderUpdateBody(
                        public_config={"shop_id": "new-shop", "hash_algorithm": "SHA256", "is_test": True},
                        secrets={},
                    ),
                    admin,
                    session,
                )
                self.assertTrue(updated["configured"])
                self.assertEqual(updated["secrets_set"], {"password1": True, "password2": True})

            async with self.factory() as session:
                cfg = await load_provider_config(session, "robokassa")
                self.assertEqual(cfg.public["shop_id"], "new-shop")
                self.assertEqual(cfg.secrets, {"password1": "legacy-p1", "password2": "legacy-p2"})

    async def test_manual_length_validation_and_long_caption_fallback(self) -> None:
        adapter = ManualProvider()
        with self.assertRaises(ValueError):
            adapter.validate_public_config({"requisites": "x" * 401})
        with self.assertRaises(ValueError):
            adapter.validate_public_config({"requisites": "card", "instruction": "y" * 401})
        with self.assertRaises(ValueError):
            adapter.validate_public_config({"requisites": "x" * 350, "instruction": "y" * 350})
        valid = adapter.validate_public_config({"requisites": "x" * 350, "instruction": "y" * 300})
        self.assertEqual(len(valid["requisites"]), 350)

        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            await self._configure_provider(
                "manual",
                {"requisites": "A" * 350, "instruction": "B" * 300, "require_receipt": True},
                {},
                activate=True,
            )

        async with self.factory() as session:
            session.add(Cover(id=1, slug="default", path="covers/default", enabled=True))
            user = await session.get(User, 1001)
            uc = UserCover(user_id=1001, cover_id=1, state=UserState.MENU.value)
            order = await session.get(Order, 150_000_000)
            order.title = "T" * 350
            session.add(uc)
            await session.commit()

            bot = SimpleNamespace(
                send_message=AsyncMock(),
                send_photo=AsyncMock(),
                edit_message_media=AsyncMock(),
                delete_message=AsyncMock(),
            )
            template = (
                "<b>Заказ #{order_id}</b>\n{title}\n{price} ₽\n"
                "<code>{requisites}</code>\n\n{instruction}"
            )
            with (
                patch("app.services.screens.cover_text", side_effect=lambda cid, key, **kw: template.format(**kw)),
                patch("app.keyboards.inline.cover_button", side_effect=lambda cid, key, **kw: key),
            ):
                await show_payment(bot, session, user, uc, order)
            bot.send_photo.assert_not_awaited()
            bot.edit_message_media.assert_not_awaited()
            bot.send_message.assert_awaited_once()

            # Short caption with empty instruction should collapse triple newlines.
            await self._configure_provider("manual", {"requisites": "1234", "instruction": ""}, {}, activate=True)
            bot.send_message.reset_mock()
            with (
                patch("app.services.screens.cover_text", side_effect=lambda cid, key, **kw: template.format(**kw)),
                patch("app.keyboards.inline.cover_button", side_effect=lambda cid, key, **kw: key),
                patch("app.services.screens.show_screen", new=AsyncMock()) as show_screen_mock,
            ):
                await show_payment(bot, session, user, uc, order)
            rendered_caption = show_screen_mock.await_args.args[5]
            self.assertNotIn("\n\n\n", rendered_caption)

    async def test_receipt_handlers_duplicate_and_disabled_manual_do_not_mutate(self) -> None:
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            await self._configure_provider(
                "yookassa",
                {"shop_id": "yk", "return_url": "https://example.com/ok"},
                {"secret_key": "sec"},
                activate=True,
            )

        async with self.factory() as session:
            cover = Cover(id=1, slug="default", path="covers/default", enabled=True)
            user = await session.get(User, 1001)
            user.is_banned = True
            uc = UserCover(user_id=1001, cover_id=1, state=UserState.AWAIT_PAYMENT_RECEIPT.value, current_order_id=150_000_000)
            unban = RobokassaPayment(
                id=2_000_000_010,
                user_id=1001,
                amount=500,
                status="pending",
                provider="yookassa",
                cover_id=1,
            )
            session.add_all([cover, uc, unban])
            await session.commit()

            order = await session.get(Order, 150_000_000)
            bot = SimpleNamespace(send_message=AsyncMock())
            msg = Message.model_construct(message_id=777, photo=[SimpleNamespace(file_id="f1")])

            # 1. Manual is NOT active and order/unban is not manual -> rejected without state change.
            with patch("app.keyboards.inline.cover_button", side_effect=lambda cid, key, **kw: key):
                await process_payment_receipt(msg, bot, session, user, uc, cover)
            self.assertEqual(order.status, OrderStatus.AWAITING_PAYMENT.value)
            self.assertEqual(uc.state, UserState.MENU.value)

            uc.state = UserState.AWAIT_UNBAN_RECEIPT.value
            uc.current_order_id = unban.id
            await process_unban_receipt(msg, bot, session, user, uc, cover)
            self.assertEqual(unban.status, "pending")
            self.assertEqual(uc.state, UserState.MENU.value)

            # 2. With manual order, duplicate queue_support_message -> None must NOT mutate status.
            order.payment_provider = "manual"
            unban.provider = "manual"
            uc.state = UserState.AWAIT_PAYMENT_RECEIPT.value
            uc.current_order_id = order.id
            stored = [
                StoredFile(
                    kind="image",
                    mime="image/jpeg",
                    original_name="r.jpg",
                    size=10,
                    sha256="abc",
                    path="tmp/r.jpg",
                )
            ]
            with (
                patch("app.handlers.payment.collect_telegram_media", new=AsyncMock(return_value=("", list(stored)))),
                patch("app.handlers.payment.queue_support_message", new=AsyncMock(return_value=None)),
                patch("app.handlers.payment.discard") as discard_order_spy,
            ):
                await process_payment_receipt(msg, bot, session, user, uc, cover)
            self.assertEqual(order.status, OrderStatus.AWAITING_PAYMENT.value)
            self.assertEqual(uc.state, UserState.AWAIT_PAYMENT_RECEIPT.value)
            discard_order_spy.assert_called_once()

            uc.state = UserState.AWAIT_UNBAN_RECEIPT.value
            uc.current_order_id = unban.id
            with (
                patch("app.handlers.ban.collect_telegram_media", new=AsyncMock(return_value=("", list(stored)))),
                patch("app.handlers.ban.queue_support_message", new=AsyncMock(return_value=None)),
                patch("app.handlers.ban.discard") as discard_unban_spy,
            ):
                await process_unban_receipt(msg, bot, session, user, uc, cover)
            self.assertEqual(unban.status, "pending")
            self.assertEqual(uc.state, UserState.AWAIT_UNBAN_RECEIPT.value)
            discard_unban_spy.assert_called_once()

    async def test_manual_thread_notes_needs_reply_and_avito_pending_queue(self) -> None:
        async with self.factory() as session:
            avito_user = User(id=1_000_000_000_001, full_name="Avito Client", source="avito", is_banned=False)
            tg_user = await session.get(User, 1001)
            tg_user.is_banned = True

            avito_manual = Order(
                id=150_000_010,
                user_id=avito_user.id,
                type="personal",
                status=OrderStatus.AWAITING_PAYMENT.value,
                title="Avito manual",
                price=400,
                payment_provider="manual",
            )
            avito_yookassa = Order(
                id=150_000_011,
                user_id=avito_user.id,
                type="personal",
                status=OrderStatus.AWAITING_PAYMENT.value,
                title="Avito online",
                price=500,
                payment_provider="yookassa",
            )
            review_order = Order(
                id=150_000_012,
                user_id=1001,
                type="personal",
                status=OrderStatus.PAYMENT_REVIEW.value,
                title="TG review",
                price=300,
                payment_provider="manual",
            )
            unban_reject = RobokassaPayment(
                id=2_000_000_020,
                user_id=1001,
                amount=500,
                status="review",
                provider="manual",
            )
            unban_approve = RobokassaPayment(
                id=2_000_000_021,
                user_id=avito_user.id,
                amount=500,
                status="review",
                provider="manual",
            )
            t_tg = SupportThread(user_id=1001, status="open", needs_reply=True, waiting_since=datetime.now(timezone.utc))
            t_avito = SupportThread(user_id=avito_user.id, channel="avito", status="open", needs_reply=True)
            session.add_all([avito_user, avito_manual, avito_yookassa, review_order, unban_reject, unban_approve, t_tg, t_avito])
            await session.flush()
            # Unanswered client question in t_avito -> needs_reply must stay True;
            # t_tg only has a payment_review system message -> needs_reply must clear.
            session.add(SupportThreadMessage(thread_id=t_tg.id, direction="system", kind="payment_review", body="Чек"))
            session.add(SupportThreadMessage(thread_id=t_avito.id, direction="client", kind="message", body="Есть размер?"))
            await session.commit()

        with patch("panel.routes.payments.support_events.publish"):
            async with self.factory() as session:
                fin = await session.get(Staff, 2002)
                pending = await list_manual_pending(_=fin, session=session)
                order_ids = [o["id"] for o in pending["orders"]]
                self.assertIn(150_000_012, order_ids)
                self.assertIn(150_000_010, order_ids)
                self.assertNotIn(150_000_011, order_ids)
                self.assertNotIn(150_000_000, order_ids)  # Telegram awaiting_payment excluded

                await reject_manual_order(
                    150_000_012,
                    body=RejectBody(reason="Плохое фото", target_status="awaiting_payment"),
                    me=fin,
                    session=session,
                )
                await reject_manual_unban(
                    2_000_000_020,
                    body=UnbanRejectBody(reason="Сумма меньше"),
                    me=fin,
                    session=session,
                )
                await approve_manual_unban(2_000_000_021, me=fin, session=session)

        async with self.factory() as session:
            t_tg = await session.scalar(select(SupportThread).where(SupportThread.user_id == 1001))
            t_avito = await session.scalar(select(SupportThread).where(SupportThread.user_id == 1_000_000_000_001))
            self.assertFalse(t_tg.needs_reply)
            self.assertIsNone(t_tg.waiting_since)
            self.assertTrue(t_avito.needs_reply)  # Client text question still unanswered

            unban_outbox = await session.scalar(
                select(SupportOutbox).where(SupportOutbox.kind == "unban_rejected")
            )
            self.assertIsNotNone(unban_outbox)
            self.assertEqual(unban_outbox.body, "Сумма меньше")

            tg_notes = list(
                await session.scalars(
                    select(SupportThreadMessage)
                    .where(SupportThreadMessage.thread_id == t_tg.id, SupportThreadMessage.kind == "payment_rejected")
                    .order_by(SupportThreadMessage.id.asc())
                )
            )
            self.assertEqual(len(tg_notes), 2)
            avito_note = await session.scalar(
                select(SupportThreadMessage).where(
                    SupportThreadMessage.thread_id == t_avito.id,
                    SupportThreadMessage.kind == "payment_success",
                )
            )
            self.assertIsNotNone(avito_note)

    async def test_robokassa_multipart_webhook(self) -> None:
        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            await self._configure_provider(
                "robokassa",
                {"shop_id": "rk-shop", "hash_algorithm": "MD5", "is_test": False},
                {"password1": "p1", "password2": "p2"},
                activate=True,
            )

            async with self.factory() as session:
                session.add(RobokassaPayment(id=150_000_000, user_id=1001, amount=100))
                (await session.get(User, 1001)).is_banned = True
                await session.commit()

            sig = hashlib.md5(b"100.00:150000000:p2:Shp_kind=unban").hexdigest().upper()
            form = FormData(default_to_multipart=True)
            form.add_field("OutSum", "100.00")
            form.add_field("InvId", "150000000")
            form.add_field("SignatureValue", sig)
            form.add_field("Shp_kind", "unban")

            app = create_web_application()
            with patch("app.services.payments.webhooks.session_factory", self.factory):
                async with TestClient(TestServer(app)) as client:
                    resp = await client.post("/payments/robokassa/webhook", data=form)
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(await resp.text(), "OK150000000")

        async with self.factory() as session:
            order = await session.get(Order, 150_000_000)
            self.assertEqual(order.status, OrderStatus.AWAITING_PAYMENT.value)
            self.assertEqual((await session.get(RobokassaPayment, order.id)).status, "paid")
            self.assertFalse((await session.get(User, 1001)).is_banned)

    async def test_manual_structured_fields_roundtrip(self) -> None:
        adapter = ManualProvider()

        validated = adapter.validate_public_config(
            {
                "sbp_phone": "  +7  999   000-00-00 ",
                "card_number": "2200 7000 0000 1234",
                "account_number": "40817810000000000000",
                "bank_name": "Т-Банк",
                "recipient_name": "Иван И.",
                "extra_requisites": "Комментарий: оплата заказа",
                "instruction": "Отправьте чек в бот",
                "require_receipt": True,
            }
        )
        expected_requisites = (
            "СБП: +7 999 000-00-00\n"
            "Карта: 2200 7000 0000 1234\n"
            "Счёт: 40817810000000000000\n"
            "Банк: Т-Банк\n"
            "Получатель: Иван И.\n"
            "Комментарий: оплата заказа"
        )
        self.assertEqual(validated["requisites"], expected_requisites)
        self.assertEqual(validated["sbp_phone"], "+7 999 000-00-00")
        self.assertEqual(validated["card_number"], "2200 7000 0000 1234")
        self.assertEqual(validated["account_number"], "40817810000000000000")
        self.assertEqual(validated["bank_name"], "Т-Банк")
        self.assertEqual(validated["recipient_name"], "Иван И.")
        self.assertEqual(validated["extra_requisites"], "Комментарий: оплата заказа")

        with self.assertRaises(ValueError):
            adapter.validate_public_config(
                {
                    "sbp_phone": "",
                    "card_number": "",
                    "account_number": "",
                    "bank_name": "Т-Банк",
                    "recipient_name": "Иван И.",
                    "extra_requisites": "",
                }
            )

        with patch("app.services.secret_box.get_settings", return_value=_SECRET_SETTINGS):
            await self._configure_provider(
                "manual",
                {
                    "sbp_phone": "+7 999 000-00-00",
                    "card_number": "",
                    "account_number": "",
                    "bank_name": "Т-Банк",
                    "recipient_name": "Иван И.",
                    "extra_requisites": "",
                    "instruction": "Отправьте чек",
                    "require_receipt": True,
                },
                {},
                activate=True,
            )

            async with self.factory() as session:
                cfg = await load_provider_config(session, "manual")
                instr = await adapter.create_payment(
                    invoice_id=1,
                    amount=500,
                    description="Test",
                    kind="order",
                    config=cfg,
                )
                self.assertEqual(instr.requisites, "СБП: +7 999 000-00-00\nБанк: Т-Банк\nПолучатель: Иван И.")

                legacy = adapter.validate_public_config({"requisites": "Карта 1234"})
                self.assertEqual(legacy, {"requisites": "Карта 1234", "instruction": "", "require_receipt": True})


class _FakeSessionCtx:
    def __init__(self, http_session: _FakeHttpSession) -> None:
        self._http_session = http_session

    async def __aenter__(self) -> _FakeHttpSession:
        return self._http_session

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import asyncio
import os
import unittest
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import base
from app.db.models import Order, PaymentReference, RobokassaPayment, SupportInbox, TybeePayLink, User
from app.services.payments.base import ProviderRuntimeConfig
from app.services.payments.gateway import prepare_order_payment
from app.services.payments.providers.tybee_pay import Paylink
from app.services.payments.settlement import resolve_target_by_external_id
from app.services.payments.tybee_pay import reconcile_due_tybee_links, settle_tybee_webhook


@unittest.skipUnless(os.getenv("TYBEE_TEST_POSTGRES_URL"), "requires an isolated PostgreSQL database")
class PaymentsPostgresTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        url = os.environ["TYBEE_TEST_POSTGRES_URL"]
        schema = f"tybee_pay_test_{uuid4().hex}"
        admin = create_async_engine(url)
        self.addAsyncCleanup(admin.dispose)
        async with admin.begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA {schema}"))

        async def drop_test_schema() -> None:
            async with admin.begin() as connection:
                await connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))

        self.addAsyncCleanup(drop_test_schema)
        self.engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        self.addAsyncCleanup(self.engine.dispose)
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(base.Base.metadata.create_all)
        async with self.factory() as session:
            session.add(User(id=1001))
            await session.flush()
            session.add(Order(id=150_000_000, user_id=1001, type="personal", status="cancelled", price=100))
            await session.flush()
            session.add(TybeePayLink(
                code="postgres-link", order_id=150_000_000, amount_kop=10_000,
                url="https://tybee.ru/paylink/postgres-link",
            ))
            await session.commit()

    async def test_external_invoice_resolves_only_when_all_references_agree(self) -> None:
        invoice_id = 150_000_000
        async with self.factory() as session:
            order = await session.get(Order, invoice_id)
            order.payment_provider = "enot"
            order.external_payment_id = "provider-invoice"
            session.add(PaymentReference(provider="enot", external_id="provider-invoice", order_id=invoice_id))
            self.assertEqual(await resolve_target_by_external_id(session, "enot", "provider-invoice"), ("order", invoice_id))

            order.external_payment_id = "replacement-invoice"
            self.assertEqual(await resolve_target_by_external_id(session, "enot", "provider-invoice"), ("order", invoice_id))

            session.add(RobokassaPayment(
                id=invoice_id, user_id=1001, amount=100, provider="enot", external_id="provider-invoice",
            ))
            self.assertEqual(await resolve_target_by_external_id(session, "enot", "provider-invoice"), (None, None))

    async def test_concurrent_webhooks_can_settle_while_cancel_request_is_in_flight(self) -> None:
        request_started = asyncio.Event()
        release_request = asyncio.Event()
        remote_calls = []

        async def cancel_remotely(code, amount_kop, *, cancel, **_):
            self.assertTrue(cancel)
            remote_calls.append(code)
            request_started.set()
            await release_request.wait()
            return Paylink(code, f"https://tybee.ru/paylink/{code}", amount_kop, "canceled")

        async def deliver_webhook() -> bool | None:
            async with self.factory() as session:
                settled = await settle_tybee_webhook(session, "postgres-link", Decimal(100))
                await session.commit()
                return settled

        with (
            patch("app.services.payments.tybee_pay.session_factory", self.factory),
            patch("app.services.payments.tybee_pay._fetch_remote_status", side_effect=cancel_remotely),
        ):
            worker = asyncio.create_task(reconcile_due_tybee_links())
            try:
                await asyncio.wait_for(request_started.wait(), timeout=5)
                await asyncio.wait_for(reconcile_due_tybee_links(), timeout=5)
                settled = await asyncio.wait_for(asyncio.gather(deliver_webhook(), deliver_webhook()), timeout=5)
                self.assertEqual(settled, [True, True])
            finally:
                release_request.set()
                await asyncio.wait_for(worker, timeout=5)

        self.assertEqual(remote_calls, ["postgres-link"])
        async with self.factory() as session:
            order = await session.get(Order, 150_000_000)
            link = await session.get(TybeePayLink, "postgres-link")
            self.assertEqual(order.status, "refund_pending")
            self.assertEqual(link.status, "paid")
            self.assertEqual(await session.scalar(
                select(func.count()).select_from(SupportInbox).where(SupportInbox.kind == "payment_after_cancel")
            ), 1)

    async def test_startup_migrates_existing_links_and_allows_a_second_attempt(self) -> None:
        async with self.engine.begin() as connection:
            for sql in (
                "DROP INDEX uq_tybee_pay_order_attempt",
                "DROP INDEX uq_tybee_pay_unban_attempt",
                "ALTER TABLE tybee_pay_links DROP COLUMN attempt",
                "ALTER TABLE tybee_pay_links DROP COLUMN check_failures",
                "ALTER TABLE tybee_pay_links ADD UNIQUE (order_id)",
                "ALTER TABLE tybee_pay_links ADD UNIQUE (unban_payment_id)",
            ):
                await connection.execute(text(sql))

        with patch.multiple(base, engine=self.engine, session_factory=self.factory):
            await asyncio.gather(base.init_models(), base.init_models())

        async with self.factory() as session:
            legacy = await session.get(TybeePayLink, "postgres-link")
            self.assertEqual(legacy.attempt, 1)
            self.assertEqual(legacy.check_failures, 0)
            session.add(TybeePayLink(
                code="another-link", order_id=legacy.order_id, attempt=2, amount_kop=legacy.amount_kop,
                url="https://tybee.ru/paylink/another-link",
            ))
            await session.commit()

    async def test_two_checkout_requests_issue_one_replacement_link(self) -> None:
        async with self.factory() as session:
            order = await session.get(Order, 150_000_000)
            order.status = "awaiting_payment"
            (await session.get(TybeePayLink, "postgres-link")).status = "canceled"
            await session.commit()

        started = asyncio.Event()
        release = asyncio.Event()
        checkout_started = asyncio.Event()
        config = ProviderRuntimeConfig(
            "tybee_pay", True, {"callback_url": "https://panel.example/payments/tybee_pay/webhook"},
            {"api_key": "typ_test_fixture_postgres_only"},
        )

        async def issue_link(**kwargs) -> Paylink:
            self.assertEqual(kwargs["attempt"], 2)
            started.set()
            await release.wait()
            return Paylink("replacement", "https://tybee.ru/paylink/replacement", 10_000, "active")

        async def checkout(waiting: asyncio.Event | None = None):
            async with self.factory() as session:
                order = await session.get(Order, 150_000_000)
                if waiting is not None:
                    waiting.set()
                instruction = await prepare_order_payment(session, order)
                await session.commit()
                return instruction

        with (
            patch("app.services.payments.gateway.get_active_provider_name", return_value="tybee_pay"),
            patch("app.services.payments.gateway.load_provider_config", return_value=config),
            patch("app.services.payments.tybee_pay.tybee_pay_provider.create_link", side_effect=issue_link) as provider,
        ):
            first = asyncio.create_task(checkout())
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                second = asyncio.create_task(checkout(checkout_started))
                await asyncio.wait_for(checkout_started.wait(), timeout=5)
            finally:
                release.set()
            first_result, second_result = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)

        self.assertEqual(provider.await_count, 1)
        self.assertEqual(first_result.external_id, "replacement")
        self.assertEqual(first_result, second_result)

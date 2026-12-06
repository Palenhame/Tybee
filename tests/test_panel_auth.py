from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "site" / "backend"))

from app.db.base import Base
from app.db.models import Staff
from panel import auth


class BotLoginTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_anonymous_me_preserves_pending_telegram_login(self) -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            session.add(Staff(telegram_id=101, display_name="Test admin", role="admin"))
            await session.commit()

        request = Request({"type": "http", "session": {}})
        with (
            patch.object(auth, "_login_bot_username", return_value="regression_bot"),
            patch.object(auth, "_bot_logins", {}),
        ):
            async with session_factory() as session:
                attempt = await auth.bot_login_start(request)
                deep_link_arg = parse_qs(urlsplit(attempt["url"]).query)["start"][0]
                token = deep_link_arg.removeprefix(auth.BOT_LOGIN_PREFIX)

                with self.assertRaises(HTTPException) as before:
                    await auth.current_staff(request, session)
                self.assertEqual(before.exception.status_code, 401)
                reloaded = Request({"type": "http", "session": dict(request.session)})
                response = Response()
                self.assertEqual(await auth.bot_login_poll(reloaded, response, session), {
                    "status": "pending", "url": attempt["url"], "bot_username": "regression_bot",
                })
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                await auth.confirm_bot_login(session, token, 101, None, None)

                with self.assertRaises(HTTPException) as after:
                    await auth.current_staff(reloaded, session)
                self.assertEqual(after.exception.status_code, 401)
                self.assertEqual((await auth.bot_login_poll(reloaded, Response(), session))["status"], "ok")
                self.assertEqual((await auth.current_staff(reloaded, session)).telegram_id, 101)
                self.assertEqual(await auth.bot_login_poll(request, Response(), session), {"status": "expired"})
                self.assertEqual(request.session["bot_login"], token)

    async def test_cancelled_attempt_cannot_be_resumed(self) -> None:
        request = Request({"type": "http", "session": {}})
        with (
            patch.object(auth, "_login_bot_username", return_value="regression_bot"),
            patch.object(auth, "_bot_logins", {}),
        ):
            await auth.bot_login_start(request)
            token = request.session["bot_login"]
            await auth.bot_login_cancel(request)
            self.assertFalse(auth.bot_login_pending(token))
            session = AsyncMock(spec=AsyncSession)
            self.assertEqual(await auth.bot_login_poll(request, Response(), session), {"status": "expired"})

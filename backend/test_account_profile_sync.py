"""Синхронізація username підключених акаунтів через їхні власні сесії (підмінний клієнт, тимчасова SQLite)."""
import asyncio
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from account_operations import utc_now
from account_operations_models import PrimingRecipient
from account_profile_sync import profile_sync_router
from database import Base
from models import CoordinatorRestriction, TelegramAccount
from telegram_account_ops import OwnProfile
from telegram_service import DialogSyncError, public_username
from test_classification_queue_api import ASGITransport, AsyncClient


class FakeProfiles:
    def __init__(self):
        self.profiles, self.calls, self.unauthorized, self.flood = {}, [], set(), set()

    async def read_own_profile(self, phone):
        self.calls.append(phone)
        if phone in self.unauthorized:
            raise DialogSyncError("unauthorized")
        if phone in self.flood:
            raise DialogSyncError("rate_limit", 120, scope="account")
        uid, username = self.profiles[phone]
        return OwnProfile(uid, "Ім'я", "", "", username, False, None)


class ProfileSyncTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{(directory / 'sync.db').as_posix()}")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.fake = FakeProfiles()
        async with self.sessions() as db:
            for index in range(1, 9):
                phone = f"3800{index:04}"
                db.add(TelegramAccount(id=index, name=f"Account {index}", phone=phone, username=None,
                                       status="not_connected" if index == 8 else "connected", enabled=index != 7))
                self.fake.profiles[phone] = (7000 + index, f"Real_User_{index}" if index % 2 else None)
            db.add(CoordinatorRestriction(scope="account", subject_id=5, operation="", reason="rate_limit",
                                          retry_at=utc_now() + timedelta(hours=1)))
            await db.commit()
        self.fake.unauthorized.add("38000003")
        app = FastAPI()
        self.router = profile_sync_router(self.sessions, self.fake, pause=0)
        app.include_router(self.router)
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(self.client.aclose)

    async def finished(self):
        for _ in range(200):
            state = (await self.client.get("/api/accounts/profiles/sync")).json()
            if not state["running"]:
                return state
            await asyncio.sleep(0.01)
        self.fail("синхронізація не завершилася")

    async def test_usernames_synced_from_own_sessions(self):
        started = await self.client.post("/api/accounts/profiles/sync")
        self.assertEqual(started.status_code, 202)
        state = await self.finished()
        self.assertEqual((state["total"], state["done"], state["updated"], state["with_username"],
                          state["without_username"], state["failed"], state["skipped"], state["stopped"]),
                         (6, 6, 1, 1, 3, 1, 1, None))
        self.assertNotIn("38000007", self.fake.calls, "вимкнений акаунт не використовується")
        self.assertNotIn("38000008", self.fake.calls, "непідключений акаунт не використовується")
        self.assertNotIn("38000005", self.fake.calls, "акаунт з обмеженням пропускається")
        async with self.sessions() as db:
            accounts = {row.id: row.username for row in await db.scalars(select(TelegramAccount))}
            recipients = {row.username: (row.telegram_user_id, row.method, row.account_id)
                          for row in await db.scalars(select(PrimingRecipient))}
        self.assertEqual(accounts[1], "Real_User_1")
        self.assertEqual((accounts[2], accounts[3], accounts[4]), (None, None, None), "акаунт без username лишається")
        self.assertEqual(recipients, {"real_user_1": (7001, "account", 1)}, "власний акаунт став отримувачем")

    async def test_flood_wait_stops_pass_and_restricts_account(self):
        self.fake.flood.add("38000002")
        await self.client.post("/api/accounts/profiles/sync", json={"account_ids": [1, 2, 4]})
        state = await self.finished()
        self.assertEqual((state["stopped"], state["done"]), ("rate_limit", 1))
        self.assertNotIn("38000004", self.fake.calls, "після FloodWait проходження зупиняється")
        async with self.sessions() as db:
            restriction = await db.scalar(select(CoordinatorRestriction).where(CoordinatorRestriction.subject_id == 2))
        self.assertIsNotNone(restriction)

    async def test_second_start_while_running_is_refused(self):
        gate = asyncio.Event()
        original = self.fake.read_own_profile

        async def slow(phone):
            await gate.wait()
            return await original(phone)
        self.fake.read_own_profile = slow
        await self.client.post("/api/accounts/profiles/sync", json={"account_ids": [1]})
        self.assertEqual((await self.client.post("/api/accounts/profiles/sync")).status_code, 409)
        gate.set()
        await self.finished()

    def test_collectible_username_is_public(self):
        collectible = SimpleNamespace(username=None, usernames=[SimpleNamespace(username="old", active=False),
                                                                SimpleNamespace(username="fragment_name", active=True)])
        self.assertEqual(public_username(collectible), "fragment_name")
        self.assertEqual(public_username(SimpleNamespace(username="main", usernames=None)), "main")
        self.assertIsNone(public_username(SimpleNamespace(username=None, usernames=None)))


if __name__ == "__main__":
    unittest.main()

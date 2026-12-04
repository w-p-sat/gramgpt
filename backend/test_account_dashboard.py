import unittest
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from fastapi import FastAPI
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from account_dashboard import account_dashboard_router
from database import Base
from models import CoordinatorRestriction, CoordinatorTask, TelegramAccount, TelegramAccountAvailability
from test_classification_queue_api import ASGITransport, AsyncClient


class AccountDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_paged_dashboard_and_large_account_pools(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        engine = create_async_engine(f"sqlite+aiosqlite:///{(directory / 'dashboard.db').as_posix()}")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine)

        async def db_dependency():
            async with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(account_dashboard_router(db_dependency))
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        previous = 0
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
            for size in (1, 8, 25, 50, 100, 500, 1000, 5000):
                added = size - previous
                writing = perf_counter()
                async with sessions() as db:
                    await db.execute(insert(TelegramAccount), [
                        {"id": identity, "name": f"Fixture {identity:04}", "phone": f"000{identity:08}",
                         "username": f"fixture_{identity:04}", "status": "connected"}
                        for identity in range(previous + 1, size + 1)
                    ])
                    await db.commit()
                write_ms = (perf_counter() - writing) * 1000
                previous = size
                started = perf_counter()
                response = await client.get("/api/account-dashboard")
                elapsed = (perf_counter() - started) * 1000
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual((data["counts"]["all"], data["counts"]["unknown"], data["total"]), (size, size, size))
                self.assertEqual(len(data["accounts"]), min(size, 25))
                print(f"Dashboard {size}: {elapsed:.1f} ms, {len(response.content)} bytes; "
                      f"SQLite +{added}: {write_ms:.1f} ms", flush=True)

            async with sessions() as db:
                db.add(TelegramAccountAvailability(account_id=1, state="unauthorized", checked_at=now))
                db.add(CoordinatorRestriction(scope="account", subject_id=2, operation="", reason="rate_limit",
                                              retry_at=now + timedelta(hours=4)))
                db.add(CoordinatorTask(task_type="group_search", module="bot", status="running", account_id=3,
                                       priority=10, created_at=now))
                db.add(CoordinatorTask(task_type="group_search", module="verification", status="completed",
                                       account_id=3, priority=10, created_at=now, finished_at=now))
                await db.commit()
            result = (await client.get("/api/account-dashboard", params={"state": "restricted"})).json()
            self.assertEqual([row["id"] for row in result["accounts"]], [2])
            self.assertEqual((result["counts"]["restricted"], result["counts"]["running"],
                              result["counts"]["authorization"], result["counts"]["spam_block"],
                              result["counts"]["banned"]), (1, 1, 1, 0, 0))
            found = (await client.get("/api/account-dashboard", params={"q": "@fixture_5000"})).json()
            self.assertEqual([row["id"] for row in found["accounts"]], [5000])
            detail = (await client.get("/api/account-dashboard/3")).json()
            self.assertEqual((detail["module"], detail["day"], detail["week"]), ("bot", 1, 1))
            self.assertEqual((await client.patch("/api/account-dashboard/3", json={"name": "  Оновлено  "})).json(),
                             {"name": "Оновлено"})
            tracemalloc.start()
            try:
                await client.get("/api/account-dashboard")
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            print(f"Dashboard 5000: {peak / 1024**2:.2f} MiB Python allocation peak", flush=True)

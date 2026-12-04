import asyncio
import csv
import io
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from xml.etree import ElementTree
from zipfile import ZipFile

from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import test_classification_queue_api as fixtures
from database import Base, enable_foreign_keys
from models import ClassificationJob, MessageClassification, TelegramAccount, TelegramAccountChat, TelegramChat
from parser_models import ParserProfile, ParserRunMessage
from parser_offline_ai import FIXTURE_CHAT_ID, make_parser_fixture_queue
from telegram_service import DialogSyncError, ParserTelegramMessage, read_parser_page

main = fixtures.main
ROOT = "/api/parsers"
CHAT = -100


class ParsersAPITests(unittest.IsolatedAsyncioTestCase):
    make_queue = fixtures.ClassificationQueueAPITests.make_queue
    backend = fixtures.ClassificationQueueAPITests.backend

    async def asyncSetUp(self):
        await fixtures.ClassificationQueueAPITests.asyncSetUp(self)
        event.listen(self.engine.sync_engine, "connect", enable_foreign_keys)
        self.read = self.enterContext(patch("parser_service.read_parser_page", new_callable=AsyncMock))
        self.now = datetime.now(timezone.utc) - timedelta(minutes=1)

    async def seed(self, count=3):
        async with self.sessions() as db:
            db.add_all([TelegramAccount(
                id=i, name=f"Fixture {i}", phone=f"{i:06}", role="monitoring", status="connected",
            ) for i in range(1, count + 1)])
            db.add_all([
                TelegramChat(telegram_chat_id=CHAT, title="Fixture", username="approved_fixture",
                             chat_type="supergroup", observed_at=self.now),
                TelegramChat(telegram_chat_id=-101, title="Other", chat_type="channel", observed_at=self.now),
                TelegramChat(telegram_chat_id=77, title="Private fixture", chat_type="private", observed_at=self.now),
            ])
            await db.flush()
            db.add_all([TelegramAccountChat(
                account_id=i, telegram_chat_id=CHAT, active=True, rights={"can_read": True}, last_seen_at=self.now,
            ) for i in range(1, count + 1)])
            await db.commit()

    def message(self, identity, content="ШУКАЮ роботу", kind="text", **options):
        return ParserTelegramMessage(
            identity, options.get("date", self.now), options.get("edit_date"), kind, content,
            options.get("contact", False),
        )

    async def api(self, client, method, endpoint, status=200, **options):
        response = await client.request(method, ROOT + endpoint, **options)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    async def allow(self, client, value=True):
        response = await client.put(f"/api/chats/{CHAT}/permissions/parser_read", json={"allowed": value})
        self.assertEqual(response.status_code, 200)

    async def profile(self, client, **options):
        return await self.api(client, "POST", "/profiles", 201, json={
            "name": "Fixture", "account_ids": [2], "chat_ids": [CHAT], **options,
        })

    async def start(self, client, profile):
        return (await self.api(client, "POST", f"/profiles/{profile['id']}/start", 201))["id"]

    async def dispatch(self, client):
        self.assertTrue((await client.post("/api/coordinator/start")).json()["running"])

    async def wait_run(self, client, run_id, predicate):
        async with asyncio.timeout(25):
            while True:
                state = await self.api(client, "GET", f"/runs/{run_id}")
                if predicate(state):
                    return state
                await asyncio.sleep(0.05)

    async def test_catalog_profile_permissions_and_pool_limit(self):
        async with self.backend(automation_on=False) as (client, _):
            await self.seed(100)
            self.assertEqual(await self.api(client, "GET", "/capabilities"), {
                "ai_status": "blocked", "ai_reason": "telegram_content_not_authorized",
            })
            scopes = await self.api(client, "GET", "/sources")
            self.assertEqual({row["telegram_chat_id"] for row in scopes}, {CHAT, -101})
            self.assertTrue(all(not row["permissions"]["parser_read"] for row in scopes))
            imported = await self.api(client, "POST", "/sources/import", json={
                "entries": ["@approved_fixture", "https://t.me/approved_fixture", "-100", "invalid /"],
            })
            self.assertEqual(imported, {"added": 2, "duplicates": 1, "invalid_rows": [4]})
            self.assertEqual((await client.put("/api/chats/77/permissions/parser_read", json={"allowed": True})).status_code, 404)
            await self.api(client, "GET", f"/sources/{CHAT}/neuro", 403)
            await self.allow(client)
            linkage = await self.api(client, "GET", f"/sources/{CHAT}/neuro")
            self.assertEqual(linkage, {"telegram_chat_id": CHAT, "title": "Fixture", "monitoring": False, "ai_analysis": False})
            ids = list(range(1, 101))
            profile = await self.profile(client, account_ids=ids)
            self.assertEqual((await self.api(client, "GET", "/profiles"))[0]["account_ids"], ids)
            endpoint = f"/profiles/{profile['id']}"
            self.assertEqual(await self.api(client, "GET", endpoint), profile)
            await self.api(client, "POST", endpoint + "/start", 409)
            for accounts in ([101], [1, 1], [*ids, 101]):
                await self.api(client, "PUT", endpoint, 422, json={
                    "name": "Invalid", "account_ids": accounts, "chat_ids": [CHAT],
                })
            await self.api(client, "PUT", endpoint, json={"name": "Changed", "account_ids": [1], "chat_ids": [-101]})
            await self.api(client, "DELETE", endpoint)
            await self.api(client, "GET", endpoint, 404)
            self.read.assert_not_awaited()

    async def test_end_to_end_pages_dedup_search_export_and_delete(self):
        async with self.backend() as (client, _):
            await self.seed()
            await self.allow(client)
            messages = [self.message(i) for i in range(70, 0, -1)]
            messages[0] = self.message(70, "=ШУКАЮ роботу")
            messages[1] = self.message(69, "ШУКАЮ роботу +380 67 123 4567")
            messages[2] = self.message(68, kind="photo")
            messages[-1] = self.message(1, date=self.now - timedelta(days=8))

            async def page(phone, chat_id, cursor, limit, *, before):
                self.assertEqual((phone, chat_id), ("000002", CHAT))
                self.assertLessEqual(limit, 50)
                self.assertGreater(before, self.now)
                return [value for value in messages if not cursor or value.id < cursor][:limit]

            self.read.side_effect = page
            profile = await self.profile(client, keywords=["шукаю роботу"], kinds=["text"])
            run_id = await self.start(client, profile)
            await self.api(client, "POST", f"/profiles/{profile['id']}/start", 409)
            await self.api(client, "DELETE", f"/profiles/{profile['id']}", 409)
            await self.api(client, "POST", f"/runs/{run_id}/results/delete", 409, json={"record_ids": [1]})
            await self.dispatch(client)
            state = await self.wait_run(client, run_id, lambda item: item["status"] == "completed")
            self.assertEqual(state["totals"], {
                "pages": 2, "scanned": 69, "saved": 67, "filtered": 1, "skipped": 1, "duplicates": 0,
            })
            self.assertEqual(state["sources"][0]["stop_reason"], "date_boundary")
            self.assertEqual([call.args[2] for call in self.read.await_args_list], [0, 21])
            endpoint = f"/runs/{run_id}"
            filtered = await self.api(client, "GET", endpoint + "/results", params={
                "q": "шукаю РОБОТУ", "kind": "text", "chat_id": CHAT, "limit": 1, "offset": 1, "sort": "oldest",
            })
            self.assertEqual(filtered["total"], 67)
            self.assertEqual(filtered["items"][0]["message_id"], 67)
            self.assertEqual(filtered["items"][0]["ai_status"], "blocked")
            self.assertEqual((await self.api(client, "GET", endpoint + "/results", params={
                "date_from": (self.now + timedelta(seconds=1)).isoformat(),
            }))["total"], 0)
            for kind in ("json", "csv", "xlsx"):
                response = await client.get(ROOT + endpoint + "/export", params={"format": kind, "q": "=шукаю"})
                self.assertEqual(response.status_code, 200)
                self.assertIn("attachment", response.headers["content-disposition"])
                if kind == "json":
                    self.assertEqual([row["message_id"] for row in response.json()], [70])
                elif kind == "csv":
                    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
                    self.assertTrue(rows[0]["content"].startswith("'="))
                else:
                    with ZipFile(io.BytesIO(response.content)) as book:
                        sheet = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
                        self.assertEqual(len(sheet.findall(".//{*}row")), 2)
                        self.assertTrue(any(item.text and item.text.startswith("'=") for item in sheet.findall(".//{*}t")))
            messages[3] = self.message(67, "Шукаю роботу водієм", edit_date=self.now + timedelta(seconds=1))
            messages[4] = self.message(66, "Updated +380 67 123 4567", edit_date=self.now + timedelta(seconds=1))
            second = await self.start(client, profile)
            second_state = await self.wait_run(client, second, lambda item: item["status"] == "completed")
            self.assertEqual(second_state["totals"]["duplicates"], 66)
            edited = await self.api(client, "GET", endpoint + "/results", params={"q": "водієм"})
            self.assertEqual([row["message_id"] for row in edited["items"]], [67])
            self.assertEqual((await self.api(client, "GET", "/storage"))["messages"], 66)
            self.assertEqual((await self.api(client, "GET", "/storage"))["result_links"], 132)
            history = await self.api(client, "GET", "/runs", params={"profile_id": profile["id"]})
            self.assertEqual([row["id"] for row in history], [second, run_id])
            record_id = edited["items"][0]["record_id"]
            await self.api(client, "POST", endpoint + "/results/delete", 422, json={"record_ids": []})
            removed = await self.api(client, "POST", endpoint + "/results/delete", json={
                "record_ids": [record_id, record_id, 99999],
            })
            self.assertEqual(removed, {"deleted": 1})
            self.assertEqual((await self.api(client, "GET", endpoint + "/results"))["total"], 65)
            self.assertEqual((await self.api(client, "GET", f"/runs/{second}/results"))["total"], 66)
            self.assertEqual((await self.api(client, "GET", "/storage"))["result_links"], 131)
            await self.allow(client, False)
            self.assertEqual((await self.api(client, "GET", endpoint + "/results"))["total"], 0)
            self.assertEqual((await self.api(client, "GET", endpoint + "/export", params={"format": "json"})), [])
            self.assertEqual(await self.api(client, "DELETE", endpoint + "/results"), {"deleted": 65})
            self.assertEqual((await self.api(client, "GET", "/storage"))["messages"], 66)
            await self.api(client, "DELETE", f"/profiles/{profile['id']}")
            self.assertEqual((await self.api(client, "GET", "/storage"))["messages"], 0)
            self.classify.assert_not_called()

    async def test_pause_resume_inflight_emergency_and_schedule_restart(self):
        async with self.backend() as (client, _):
            await self.seed()
            await self.allow(client)
            profile = await self.profile(client, interval_minutes=1)
            run_id = await self.start(client, profile)
            entered = asyncio.Event()
            release = asyncio.Event()

            async def blocked(*_, **_options):
                entered.set()
                await release.wait()
                return [self.message(1)]

            self.read.side_effect = blocked
            await self.dispatch(client)
            try:
                await asyncio.wait_for(entered.wait(), 8)
                await self.api(client, "POST", f"/runs/{run_id}/control/pause")
                await self.api(client, "POST", f"/runs/{run_id}/control/resume")
                self.read.side_effect = None
                self.read.return_value = [self.message(2)]
            finally:
                release.set()
            await self.wait_run(client, run_id, lambda item: item["status"] == "completed")
            results = await self.api(client, "GET", f"/runs/{run_id}/results")
            self.assertEqual([row["message_id"] for row in results["items"]], [2])
            self.assertEqual(self.read.await_count, 2)
            self.assertFalse((await client.post("/api/coordinator/emergency-stop")).json()["running"])
            await self.api(client, "POST", f"/profiles/{profile['id']}/start", 409)
            async with self.sessions() as db:
                await db.execute(update(ParserProfile).values(next_run_at=self.now.replace(tzinfo=None)))
                await db.commit()
        async with self.backend(automation_on=False) as (client, _):
            self.assertEqual(self.read.await_count, 2)
            self.assertEqual((await client.post("/api/coordinator/start")).status_code, 409)
            await client.post("/api/coordinator/reset-emergency")
            await client.put("/api/coordinator/automation", json={"enabled": True})
            await self.dispatch(client)
            async with asyncio.timeout(12):
                while len(history := await self.api(client, "GET", "/runs")) < 2:
                    await asyncio.sleep(0.05)
            self.assertEqual(history[0]["trigger"], "schedule")
            await self.wait_run(client, history[0]["id"], lambda item: item["status"] == "completed")
            self.assertEqual(self.read.await_count, 3)

    async def test_storage_retention_and_safe_errors(self):
        async with self.backend() as (client, _):
            await self.seed()
            await self.allow(client)
            limits = {"max_messages": 1, "max_text_bytes": 200, "max_result_links": 10}
            self.assertEqual(await self.api(client, "PUT", "/storage", json=limits), limits)
            profile = await self.profile(client, retention_days=1)
            self.read.return_value = [self.message(2), self.message(1)]
            run_id = await self.start(client, profile)
            await self.dispatch(client)
            await self.wait_run(client, run_id, lambda item: item["status"] == "failed")
            errors = await self.api(client, "GET", f"/runs/{run_id}/errors")
            self.assertEqual([item["category"] for item in errors], ["storage_limit"])
            async with self.sessions() as db:
                await db.execute(update(ParserRunMessage).values(expires_at=self.now.replace(tzinfo=None)))
                await db.commit()
            self.assertEqual((await self.api(client, "GET", f"/runs/{run_id}/results"))["total"], 0)
            self.assertEqual(await self.api(client, "POST", "/storage/prune"), {"deleted": 1})
            self.assertEqual((await self.api(client, "GET", "/storage"))["messages"], 0)
            self.read.side_effect = DialogSyncError("unauthorized")
            second = await self.start(client, profile)
            await self.wait_run(client, second, lambda item: item["status"] == "failed")
            errors = await self.api(client, "GET", f"/runs/{second}/errors")
            self.assertEqual(errors[0]["category"], "unauthorized")

    async def test_stopped_run_is_terminal_and_revoked_source_is_skipped(self):
        async with self.backend() as (client, _):
            await self.seed()
            await self.allow(client)
            profile = await self.profile(client)
            run_id = await self.start(client, profile)
            self.assertEqual((await self.api(client, "POST", f"/runs/{run_id}/control/stop"))["status"], "stopped")
            await self.api(client, "POST", f"/runs/{run_id}/control/resume", 409)
            await self.allow(client, False)
            second = await self.start(client, profile)
            await self.dispatch(client)
            await self.wait_run(client, second, lambda item: item["status"] == "failed")
            self.read.assert_not_awaited()

    async def test_interrupted_second_page_restarts_from_committed_cursor(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def page(_phone, _chat, cursor, _limit, **_options):
            if not cursor:
                return [self.message(i) for i in range(60, 10, -1)]
            entered.set()
            await release.wait()
            return [self.message(10)]

        self.read.side_effect = page
        async with self.backend() as (client, _):
            await self.seed()
            await self.allow(client)
            run_id = await self.start(client, await self.profile(client))
            await self.dispatch(client)
            try:
                await asyncio.wait_for(entered.wait(), 12)
                state = await self.api(client, "GET", f"/runs/{run_id}")
                self.assertEqual(state["sources"][0]["cursor"], 11)
                await self.api(client, "POST", f"/runs/{run_id}/control/pause")
            finally:
                release.set()
        self.assertEqual([call.args[2] for call in self.read.await_args_list], [0, 11])
        async with self.backend() as (client, _):
            await self.api(client, "POST", f"/runs/{run_id}/control/resume")
            await self.dispatch(client)
            await self.wait_run(client, run_id, lambda item: item["status"] == "completed")
            self.assertEqual((await self.api(client, "GET", f"/runs/{run_id}/results"))["total"], 51)
            self.assertEqual([call.args[2] for call in self.read.await_args_list], [0, 11, 11])

    async def test_flood_wait_pauses_without_switching_accounts(self):
        instant = datetime.now(timezone.utc)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        self.enterContext(patch("coordinator_service.datetime", Clock))
        self.enterContext(patch("automation_control.datetime", Clock))
        async with self.backend() as (client, _):
            await self.seed()
            await self.allow(client)
            self.read.side_effect = [DialogSyncError("rate_limit", 1), [self.message(1)]]
            run_id = await self.start(client, await self.profile(client, account_ids=[2, 3]))
            await self.dispatch(client)
            async with asyncio.timeout(10):
                while not (await client.get("/api/coordinator/status")).json()["paused"]:
                    await asyncio.sleep(0.05)
            self.assertEqual(self.read.await_count, 1)
            self.assertEqual((await client.post("/api/coordinator/resume")).status_code, 409)
            self.assertEqual(self.read.await_count, 1)
            instant += timedelta(seconds=2)
            await self.wait_run(client, run_id, lambda item: item["status"] == "completed")
            self.assertEqual([call.args[0] for call in self.read.await_args_list], ["000002", "000002"])
            self.assertEqual((await self.api(client, "GET", f"/runs/{run_id}/errors"))[0]["category"], "rate_limit")

    async def test_reads_share_coordinator_limit_across_sources(self):
        async with self.backend() as (client, _):
            await self.seed()
            async with self.sessions() as db:
                db.add(TelegramChat(telegram_chat_id=-102, title="Third", chat_type="group", observed_at=self.now))
                await db.flush()
                db.add_all([TelegramAccountChat(
                    account_id=account, telegram_chat_id=chat, active=True,
                    rights={"can_read": True}, last_seen_at=self.now,
                ) for account in (1, 2, 3) for chat in (-101, -102)])
                await db.commit()
            chats = [CHAT, -101, -102]
            for chat in chats:
                response = await client.put(f"/api/chats/{chat}/permissions/parser_read", json={"allowed": True})
                self.assertEqual(response.status_code, 200)
            both_entered, release = asyncio.Event(), asyncio.Event()
            active = set()
            peak = 0

            async def page(phone, *_args, **_options):
                nonlocal peak
                self.assertNotIn(phone, active)
                active.add(phone)
                peak = max(peak, len(active))
                if len(active) == 2:
                    both_entered.set()
                try:
                    await release.wait()
                    return [self.message(1)]
                finally:
                    active.remove(phone)

            self.read.side_effect = page
            run_id = await self.start(client, await self.profile(client, account_ids=[1, 2, 3], chat_ids=chats))
            await self.dispatch(client)
            try:
                await asyncio.wait_for(both_entered.wait(), 12)
                self.assertEqual(self.read.await_count, 2)
            finally:
                release.set()
            state = await self.wait_run(client, run_id, lambda item: item["status"] == "completed")
            self.assertEqual(state["totals"]["saved"], 3)
            self.assertEqual(peak, 2)

    async def test_additive_migration_creates_backup_before_schema_changes(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("CREATE TABLE legacy_fixture (value TEXT)")
            db.execute("INSERT INTO legacy_fixture VALUES ('preserved')")
            db.commit()
        with patch.object(fixtures.database, "engine", self.engine), patch.object(main, "init_db", fixtures.database.init_db):
            async with self.backend() as (client, _):
                await self.api(client, "GET", "/storage")
        (backup,) = (self.db_path.parent / "backups").glob("*.db")
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("SELECT value FROM legacy_fixture").fetchone(), ("preserved",))
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='parser_profiles'").fetchone())
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT value FROM legacy_fixture").fetchone(), ("preserved",))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    async def test_duplicate_counter_migration_preserves_legacy_unknown_value(self):
        async with self.backend() as (client, _):
            await self.seed()
            run = await self.start(client, await self.profile(client))
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("ALTER TABLE parser_run_sources DROP COLUMN duplicates")
            db.commit()
        with patch.object(fixtures.database, "engine", self.engine), patch.object(main, "init_db", fixtures.database.init_db):
            async with self.backend() as (client, _):
                state = await self.api(client, "GET", f"/runs/{run}")
                self.assertIsNone(state["sources"][0]["duplicates"])
                self.assertIsNone(state["totals"]["duplicates"])
                self.assertEqual(state["sources"][0]["chat_id"], CHAT)
        (backup,) = (self.db_path.parent / "backups").glob("*.db")
        with closing(sqlite3.connect(backup)) as db:
            self.assertNotIn("duplicates", [row[1] for row in db.execute("PRAGMA table_info(parser_run_sources)")])

    async def test_offline_ai_reuses_queue_and_result_without_live_client(self):
        with self.assertRaises(ValueError):
            make_parser_fixture_queue(self.sessions, Mock())
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        fake = Mock(return_value=self.result.model_copy(update={"occupation": "Водій", "country": "Польща"}))
        queue = make_parser_fixture_queue(sessions, fake)
        self.addAsyncCleanup(queue.stop)
        finished = asyncio.Event()
        finish = queue._finish

        async def observe_finish(*args, **kwargs):
            await finish(*args, **kwargs)
            finished.set()

        queue._finish = observe_finish
        job = await queue.enqueue(FIXTURE_CHAT_ID, 1, "Synthetic text")
        await queue.start()
        await asyncio.wait_for(finished.wait(), 12)
        await queue.stop()
        async with sessions() as db:
            self.assertEqual((await db.get(ClassificationJob, job)).status, "completed")
            result = await db.get(MessageClassification, (FIXTURE_CHAT_ID, 1))
            self.assertEqual((result.is_job_seeker, result.occupation, result.country), (True, "Водій", "Польща"))
        fake.assert_called_once()
        self.classify.assert_not_called()

    async def test_telegram_adapter_uses_date_and_cursor_without_author_or_media(self):
        chat_id = -1000000000042
        entity = fixtures.ClassificationQueueAPITests.synthetic_channel(self)
        fake = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock(), get_entity=AsyncMock(return_value=entity),
                               is_user_authorized=AsyncMock(return_value=True))
        calls = []

        async def messages(peer, **options):
            self.assertIs(peer, entity)
            calls.append(options)
            yield SimpleNamespace(
                id=5, date=self.now, media=type("MessageMediaContact", (), {})(), message="",
                from_id=9999999, sender_id=9999999,
            )

        fake.iter_messages = messages
        with patch("telegram_service.TelegramClient", return_value=fake), patch("telegram_service.get_session_path"):
            first = await read_parser_page("000001", chat_id, 0, 50, before=self.now)
            await read_parser_page("000001", chat_id, 6, 50, before=self.now)
            with self.assertRaises(ValueError):
                await read_parser_page("000001", -1000000000043, 0, 50, before=self.now)
        self.assertEqual(calls, [{"limit": 50, "offset_date": self.now}, {"limit": 50, "offset_id": 6}])
        self.assertTrue(first[0].has_contact_entity)
        self.assertFalse(hasattr(first[0], "sender_id"))
        self.assertEqual(fake.disconnect.await_count, 3)

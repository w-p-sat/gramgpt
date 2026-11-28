import asyncio
import csv
import io
import sqlite3
import struct
import unittest
import zlib
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree
from zipfile import ZipFile

from sqlalchemy import event, select, update
from telethon.errors import FloodWaitError, SlowModeWaitError

import database
import test_classification_queue_api as fixtures
from backup_sqlite import restore
from mailing_models import MailingRun, MailingSlot
from models import CoordinatorControl, CoordinatorTask, PublicationPlan, TelegramAccount, TelegramAccountChat, TelegramChat
from publication_plans_api import publication_day_bounds
from telegram_service import PublicationNotSent


ROOT = "/api/chat-mailings"
CHAT = -10021


def png_fixture():
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\xff\xff\xff")) + chunk(b"IEND", b""))


def mp4_fixture():
    def box(tag, data):
        return struct.pack(">I4s", len(data) + 8, tag) + data
    return box(b"ftyp", b"isom\x00\x00\x00\x00") + box(b"moov", box(b"mvhd", b"fixture")) + box(b"mdat", b"fixture")


class MailingAPITests(unittest.IsolatedAsyncioTestCase):
    make_queue = fixtures.ClassificationQueueAPITests.make_queue
    backend = fixtures.ClassificationQueueAPITests.backend

    async def asyncSetUp(self):
        await fixtures.ClassificationQueueAPITests.asyncSetUp(self)
        event.listen(self.engine.sync_engine, "connect", database.enable_foreign_keys)
        self.media = self.db_path.parent / "test-media"
        self.enterContext(patch("mailing_media.MEDIA_ROOT", self.media))
        self.sender = self.enterContext(patch("publication_service.publish_recruiting_announcement", new_callable=AsyncMock))
        self.sender.side_effect = AssertionError("Unexpected publication")
        self.enterContext(patch("telegram_service.TelegramClient", side_effect=AssertionError("Real client forbidden")))

    async def request(self, client, method, path, status=200, *, base=ROOT, **kwargs):
        result = await client.request(method, base + path, **kwargs)
        self.assertEqual(result.status_code, status, result.text)
        return result.json() if result.content else None

    async def seed(self, client, accounts=2, *, approve=True):
        self.policy_data = {"rules": "Synthetic permission", "timezone": "Europe/Kyiv",
                            "max_posts_per_day": 2, "enabled": True}
        async with self.sessions() as db:
            db.add_all(TelegramAccount(id=i, name=f"Recruiter {i}", phone=f"000{i:04d}", role="recruiting",
                                      status="connected") for i in range(1, accounts + 1))
            db.add_all(TelegramChat(telegram_chat_id=identity, title=f"Fixture {identity}", username=username,
                                   chat_type=kind, observed_at=self.aware_now().replace(tzinfo=None))
                       for identity, kind, username in ((CHAT, "supergroup", "fixture_group"),
                                                       (-22, "channel", None), (23, "private", None)))
            await db.flush()
            db.add_all(TelegramAccountChat(account_id=i, telegram_chat_id=CHAT, active=True,
                                          rights={"can_read": True, "can_send_text": True, "can_send_photos": i != 1,
                                                  "can_send_videos": True},
                                          last_seen_at=self.aware_now().replace(tzinfo=None))
                       for i in range(1, accounts + 1))
            await db.commit()
        self.policy = await self.request(client, "PUT", f"/publication-sources/{CHAT}", base="/api",
                                         json=self.policy_data)
        vacancy = await self.request(client, "POST", "/vacancies", 201, base="/api", json={
            "title": "Driver", "country": "Switzerland", "description": "Synthetic vacancy",
            "source": "urn:test:chat-mailings", "valid_until": "2099-12-31",
        })
        self.vacancy = vacancy["id"]
        await self.request(client, "POST", f"/vacancies/{self.vacancy}/verify", base="/api")
        template = await self.request(client, "POST", "/publication-templates", 201, base="/api",
                                      json={"name": "Synthetic", "body": "{title} in {country}"})
        self.template = template["id"]
        if approve:
            await self.approve(client)

    @staticmethod
    def aware_now():
        return datetime.now(timezone.utc)

    async def approve(self, client):
        return await self.request(client, "PUT", f"/sources/{CHAT}/approval", json={
            "enabled": True, "rules_reviewed_at": self.policy["updated_at"], "allow_photo": True, "allow_video": True,
        })

    def profile_body(self, **changes):
        return {"name": "Fixture", "account_ids": [2], "chat_ids": [CHAT],
                "vacancy_id": self.vacancy, "template_id": self.template,
                "scheduled_at": (self.aware_now() + timedelta(minutes=5)).isoformat(), **changes}

    async def profile(self, client, **changes):
        return await self.request(client, "POST", "/profiles", 201, json=self.profile_body(**changes))

    async def start(self, client, profile, status=201, **options):
        return await self.request(client, "POST", f"/profiles/{profile['id']}/start", status, json=options)

    async def make_due(self, run_id):
        async with self.sessions() as db:
            where = select(MailingSlot.plan_id).where(MailingSlot.run_id == run_id)
            await db.execute(update(PublicationPlan).where(PublicationPlan.id.in_(where)).values(
                scheduled_at=self.aware_now().replace(tzinfo=None) - timedelta(seconds=1),
            ))
            await db.commit()

    async def await_state(self, client, run, state):
        async with asyncio.timeout(15):
            while True:
                current = await self.request(client, "GET", f"/runs/{run['id']}")
                if current["counts"].get(state):
                    return current
                await asyncio.sleep(0.05)

    async def live(self, client, **changes):
        profile = await self.profile(client, enabled=True, dry_run=False, **changes)
        await self.start(client, profile, status=409)
        simulated = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
        self.assertTrue(simulated["eligible"], simulated)
        run = await self.start(client, profile, confirm_publish=True, confirm_recruiters=True,
                               approval_token=simulated["approval_token"])
        await self.make_due(run["id"])
        return profile, run

    async def test_profiles_scope_import_rules_and_review_token(self):
        async with self.backend() as (client, _):
            await self.seed(client, 101, approve=False)
            self.assertEqual([row["telegram_chat_id"] for row in await self.request(client, "GET", "/sources")], [CHAT])
            imported = await self.request(client, "POST", "/sources/import", json={
                "entries": ["@fixture_group", "https://t.me/fixture_group", str(CHAT)],
            })
            self.assertEqual((imported["added"], imported["duplicates"]), (2, 1))
            pool = list(range(2, 102))
            profile = await self.profile(client, account_ids=pool)
            named = await self.profile(client, name="Пошук Рекрутера")
            matched = await self.request(client, "GET", "/profiles", params={"q": "рекрутера", "state": "disabled"})
            self.assertEqual([row["id"] for row in matched], [named["id"]])
            self.assertEqual(await self.request(client, "GET", "/profiles", params={"q": "%"}), [])
            self.assertEqual(profile["account_ids"], pool)
            self.assertFalse(profile["enabled"])
            self.assertTrue(profile["dry_run"])
            path = f"/profiles/{profile['id']}"
            for changes in ({"account_ids": list(range(1, 102))}, {"account_ids": [2, 2]},
                            {"account_ids": [200]}, {"chat_ids": [-22]}, {"chat_ids": [23]}):
                await self.request(client, "PUT", path, 422, json=self.profile_body(**changes))
            await self.start(client, profile, 409)
            preview = await self.request(client, "GET", path + "/preview", params={"chat_id": CHAT})
            self.assertEqual(preview["text"], "Driver in Switzerland")
            self.assertIn("source_not_approved", preview["sources"][0]["errors"])
            await self.approve(client)
            self.assertTrue((await self.request(client, "GET", f"/sources/{CHAT}/approval"))["enabled"])
            first = await self.request(client, "PUT", path, json=self.profile_body(enabled=True, dry_run=False))
            proof = (await self.request(client, "POST", path + "/simulate"))["approval_token"]
            await self.request(client, "PUT", path, json=self.profile_body(enabled=True, dry_run=False, name="Changed"))
            await self.start(client, first, 409, confirm_publish=True, confirm_recruiters=True, approval_token=proof)
            duplicate = await self.request(client, "POST", path + "/copy", 201, json={"name": "Copy"})
            self.assertFalse(duplicate["enabled"])
            self.assertTrue(duplicate["dry_run"])
            await self.request(client, "DELETE", f"/profiles/{duplicate['id']}", 204)
            await self.request(client, "GET", f"/profiles/{duplicate['id']}", 404)
            self.policy = await self.request(client, "PUT", f"/publication-sources/{CHAT}", base="/api",
                                             json={**self.policy_data, "rules": "Updated permission"})
            self.assertFalse((await self.request(client, "POST", path + "/simulate"))["eligible"])
            await self.approve(client)
            self.assertTrue((await self.request(client, "POST", path + "/simulate"))["eligible"])
            self.sender.assert_not_awaited()

    async def test_simulation_pause_restart_history_export_and_stop(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            profile = await self.profile(client, enabled=True)
            run = await self.start(client, profile)
            path = f"/runs/{run['id']}"
            await self.make_due(run["id"])
            await self.request(client, "POST", path + "/pause")
            await self.request(client, "DELETE", f"/profiles/{profile['id']}", 409)
            self.assertEqual((await self.request(client, "GET", path))["counts"], {"planned": 1})
        async with self.backend() as (client, _):
            self.assertEqual((await self.request(client, "GET", path))["status"], "paused")
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.request(client, "POST", path + "/resume")
            self.assertEqual((await self.await_state(client, run, "simulated"))["processed"], 1)
            rows = await self.request(client, "GET", path + "/tasks")
            self.assertEqual((rows[0]["status"], rows[0]["account_id"]), ("simulated", 2))
            self.assertEqual(await self.request(client, "GET", "/calendar", params={"status": "simulated"}), rows)
            self.assertEqual(await self.request(client, "GET", "/calendar", params={"q": "FIXTURE"}), rows)
            self.assertEqual(await self.request(client, "GET", "/calendar", params={"account_id": 1}), [])
            for by, identity in (("profile", profile["id"]), ("account", 2), ("source", CHAT)):
                self.assertEqual(await self.request(client, "GET", "/statistics", params={"group": by, "q": "FIXTURE"}),
                                 [{"id": identity, "counts": {"simulated": 1}}])
            result = await client.get(ROOT + "/reports", params={"format": "csv", "run_id": run["id"]})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(next(csv.DictReader(io.StringIO(result.content.decode("utf-8-sig"))))["status"], "simulated")
            result = await client.get(ROOT + "/reports", params={"format": "xlsx", "run_id": run["id"]})
            self.assertEqual(result.status_code, 200)
            with ZipFile(io.BytesIO(result.content)) as archive:
                sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
                self.assertIn("simulated", [node.text for node in sheet.iter() if node.tag.endswith("}t")])
            await self.request(client, "GET", "/runs", params={"profile_id": profile["id"], "limit": 1})
            another = await self.start(client, profile)
            self.assertEqual((await self.request(client, "POST", f"/runs/{another['id']}/stop"))["counts"], {"cancelled": 1})
            self.sender.assert_not_awaited()

    async def test_media_limits_permissions_and_fake_live_publication(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            data = png_fixture()
            await self.request(client, "POST", "/media", 422, content=b"invalid")
            await self.request(client, "PUT", "/storage", json={"max_bytes": len(data)})
            uploaded = await self.request(client, "POST", "/media", 201, content=data)
            self.assertEqual((await client.get(ROOT + f"/media/{uploaded['id']}")).content, data)
            await self.request(client, "POST", "/media", 409, content=data)
            self.assertEqual(len(list(self.media.iterdir())), 1)
            self.assertEqual((await self.request(client, "GET", "/storage"))["used_bytes"], len(data))
            self.assertEqual((await self.request(client, "GET", "/media"))[0]["kind"], "photo")

            async def send(phone, chat_id, text, can_send, *, attachment, media_kind):
                self.assertEqual((phone, chat_id, text, media_kind), ("0000002", CHAT, "Driver in Switzerland", "photo"))
                self.assertEqual(attachment.read_bytes(), data)
                self.assertTrue(await can_send())
                self.assertTrue(await can_send())
                return 42

            self.sender.side_effect = send
            profile, run = await self.live(client, account_ids=[1, 2], media_id=uploaded["id"])
            await self.request(client, "DELETE", f"/media/{uploaded['id']}", 409)
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "published")
            task = (await self.request(client, "GET", f"/runs/{run['id']}/tasks"))[0]
            self.assertEqual((task["account_id"], task["telegram_message_id"]), (2, 42))
            await self.request(client, "DELETE", f"/profiles/{profile['id']}", 204)
            await self.request(client, "DELETE", f"/media/{uploaded['id']}", 204)
            self.assertEqual((await self.request(client, "GET", "/storage"))["used_bytes"], 0)
            video = await self.request(client, "POST", "/media", 201, content=mp4_fixture())
            self.assertEqual(video["kind"], "video")
            self.sender.assert_awaited_once()

    async def test_calendar_hours_and_concurrent_shared_deduplication(self):
        at = datetime(2026, 3, 29, 12)
        start, end = publication_day_bounds(at, "Europe/Kyiv")
        self.assertEqual(end - start, timedelta(hours=23))
        async with self.backend() as (client, _):
            await self.seed(client)
            closed = {"timezone": "Europe/Kyiv", "windows": []}
            profile = await self.profile(client, enabled=True, hours=closed)
            blocked = await self.start(client, profile, 409)
            self.assertIn("outside_campaign_hours", blocked["detail"]["sources"][0]["errors"])
            first = await self.profile(client, enabled=True)
            second = await self.profile(client, enabled=True, name="Other profile", account_ids=[1])
            results = await asyncio.gather(*(
                client.post(ROOT + f"/profiles/{profile['id']}/start", json={}) for profile in (first, second)
            ))
            self.assertCountEqual([result.status_code for result in results], [201, 409])
            loser = next(result.json() for result in results if result.status_code == 409)
            self.assertIn("duplicate", loser["detail"]["sources"][0]["errors"])
            self.sender.assert_not_awaited()

    async def test_vacancy_calendar_and_campaign_share_one_deduplication_key(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            profile = await self.profile(client, enabled=True)
            draft = await self.request(client, "POST", "/publication-drafts", 201, base="/api", json={
                "vacancy_id": self.vacancy, "template_id": self.template,
            })
            body = {"draft_id": draft["id"], "chat_id": CHAT, "rules_reviewed_at": self.policy["updated_at"],
                    "scheduled_at": profile["scheduled_at"]}
            standalone = await self.request(client, "POST", "/publication-plans", 201, base="/api", json=body)
            rejected = await self.start(client, profile, 409)
            self.assertIn("duplicate", rejected["detail"]["sources"][0]["errors"])
            await self.request(client, "POST", f"/publication-plans/{standalone['id']}/cancel", base="/api")
            await self.start(client, profile)
            await self.request(client, "POST", "/publication-plans", 409, base="/api", json=body)
            self.sender.assert_not_awaited()

    async def test_timeout_holds_shared_key_and_operator_can_confirm(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            profile, run = await self.live(client)
            self.sender.side_effect = TimeoutError("synthetic sensitive details")
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.await_state(client, run, "review")
            errors = await self.request(client, "GET", "/errors", params={"run_id": run["id"]})
            async with asyncio.timeout(5):
                while not errors:
                    await asyncio.sleep(0.05)
                    errors = await self.request(client, "GET", "/errors", params={"run_id": run["id"]})
            self.assertEqual(errors[0]["category"], "timeout")
            self.assertNotIn("sensitive", str(errors))
            second = await self.profile(client, enabled=True)
            blocked = await self.start(client, second, 409)
            self.assertIn("duplicate", blocked["detail"]["sources"][0]["errors"])
            plan = (await self.request(client, "GET", f"/runs/{run['id']}/tasks"))[0]
            reconciled = await self.request(client, "POST", f"/plans/{plan['plan_id']}/confirm-outcome",
                                            json={"telegram_message_id": 99})
            self.assertEqual(reconciled["status"], "published")
            self.sender.assert_awaited_once()

    async def test_expired_slot_and_emergency_stop_recheck(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            _, expired = await self.live(client)
            async with self.sessions() as db:
                await db.execute(update(MailingSlot).where(MailingSlot.run_id == expired["id"]).values(
                    expires_at=self.aware_now().replace(tzinfo=None) - timedelta(seconds=1),
                ))
                await db.commit()
            await self.request(client, "POST", "/coordinator/start", base="/api")
            self.assertEqual((await self.await_state(client, expired, "failed"))["status"], "completed")
            errors = await self.request(client, "GET", "/errors", params={"run_id": expired["id"]})
            self.assertEqual(errors[0]["category"], "publication_invalid")
            self.sender.assert_not_awaited()
            entered = asyncio.Event()
            ready = asyncio.Event()

            async def send(phone, chat_id, text, can_send):
                entered.set()
                await ready.wait()
                self.assertFalse(await can_send())
                raise PublicationNotSent("Stopped before dispatch")

            self.sender.side_effect = send
            profile, run = await self.live(client)
            await asyncio.wait_for(entered.wait(), 10)
            emergency = asyncio.create_task(client.post("/api/coordinator/emergency-stop"))
            try:
                async with asyncio.timeout(5):
                    while not (await client.get("/api/coordinator/status")).json()["automation"]["emergency_stopped"]:
                        await asyncio.sleep(0.05)
            finally:
                ready.set()
                self.assertEqual((await emergency).status_code, 200)
            await self.await_state(client, run, "failed")
            await self.start(client, profile, 409)
            self.sender.assert_awaited_once()

    async def test_flood_wait_and_slow_mode_hold_and_do_not_switch_accounts(self):
        for error in (FloodWaitError(request=None, capture=30), SlowModeWaitError(request=None, capture=30)):
            with self.subTest(error=type(error).__name__):
                await self.check_rate_limit(error)

    async def check_rate_limit(self, error):
        async with self.backend() as (client, _):
            await self.seed(client)
            _, run = await self.live(client, account_ids=[1, 2])
            self.sender.reset_mock(side_effect=True)
            self.sender.side_effect = error
            await self.request(client, "POST", "/coordinator/start", base="/api")
            async with asyncio.timeout(5):
                while True:
                    async with self.sessions() as db:
                        control = await db.get(CoordinatorControl, 1)
                        if control:
                            self.assertEqual(control.pause_reason, "rate_limit")
                            self.assertGreater(control.paused_until, self.aware_now().replace(tzinfo=None))
                            task = await db.scalar(select(CoordinatorTask))
                            self.assertEqual((task.account_id, task.status), (1, "pending"))
                            self.assertEqual(task.last_error, "slow_mode" if isinstance(error, SlowModeWaitError) else "flood_wait")
                            break
                    await asyncio.sleep(0.05)
            await self.request(client, "POST", "/coordinator/resume", 409, base="/api")
            self.sender.assert_awaited_once()
            self.assertEqual((await self.request(client, "GET", f"/runs/{run['id']}"))["counts"], {"planned": 1})
            self.sender.side_effect = None
            self.sender.return_value = 100
            async with self.sessions() as db:
                past = self.aware_now().replace(tzinfo=None) - timedelta(seconds=1)
                await db.execute(update(CoordinatorControl).values(paused_until=past))
                await db.execute(update(CoordinatorTask).values(available_at=past))
                await db.commit()
            await self.request(client, "POST", "/coordinator/resume", base="/api")
            await self.await_state(client, run, "published")
            self.assertEqual([call.args[0] for call in self.sender.await_args_list], ["0000001", "0000001"])
            await self.request(client, "POST", "/coordinator/emergency-stop", base="/api")
        async with self.engine.begin() as db:
            await db.run_sync(database.Base.metadata.drop_all)

    async def test_additive_migration_uses_backup_and_is_repeatable(self):
        async with self.backend(automation_on=False) as (client, _):
            await self.seed(client)
        async with self.engine.begin() as db:
            await db.run_sync(lambda conn: database.Base.metadata.drop_all(
                conn, tables=[table for table in database.Base.metadata.sorted_tables if table.name.startswith("mailing_")],
            ))
        with patch.object(database, "engine", self.engine):
            await database.init_db()
            await database.init_db()
        backups = list((self.db_path.parent / "backups").glob("*.db"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM telegram_accounts").fetchone()[0], 2)
            self.assertIsNone(backup.execute("SELECT 1 FROM sqlite_master WHERE name='mailing_runs'").fetchone())
        restored = self.db_path.parent / "restored.db"
        restore(backups[0], restored, self.db_path.parent / "restore-backups")
        with closing(sqlite3.connect(restored)) as backup:
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM telegram_accounts").fetchone()[0], 2)
        async with self.sessions() as db:
            self.assertEqual(len(list(await db.scalars(select(TelegramAccount)))), 2)
            self.assertEqual(list(await db.scalars(select(MailingRun))), [])

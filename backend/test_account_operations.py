"""Масове оформлення профілів, автори повідомлень і праймінг: API на тимчасовій SQLite з підмінними клієнтами.

Мережа до Telegram заблокована: модулі отримують підмінні адаптери, а ``telegram_service.TelegramClient``
замінено класом, що падає під час створення.
"""
import asyncio
import struct
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import account_operations
import account_profiles
import message_authors
import priming
import telegram_account_ops
from account_operations import OperationRunner, recover_operations
from account_operations_models import AccountOperationItem, AccountOperationJob, MessageAuthorRecord
from account_profiles import account_profiles_router
from database import Base
from message_authors import csv_cell, message_authors_router
from models import (
    CoordinatorRestriction, CoordinatorTask, TelegramAccount, TelegramAccountAntispam, TelegramAccountChat,
    TelegramChat,
)
from priming import priming_router
from telegram_account_ops import OwnProfile, PeerUnavailable, ProfileRejected
from telegram_service import (
    AuthorSource, DialogSyncError, ParserAuthorMessage, SourceUnavailable, author_source_entity, message_author,
    read_parser_authors_page,
)
from test_classification_queue_api import ASGITransport, AsyncClient

URL = "https://t.me/vocation_euu"
NOW = datetime.now(timezone.utc).replace(tzinfo=None)


class NoNetwork:
    def __init__(self, *args, **kwargs):
        raise AssertionError("Реальний клієнт Telegram у тестах заборонено")


def png(width=200, height=200):
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    chunk = lambda kind, data: (struct.pack(">I", len(data)) + kind + data
                                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class FakeProfiles:
    ProfileRejected = ProfileRejected

    def __init__(self, phones):
        self.profiles = {phone: {"user_id": 1000 + index, "first_name": f"Ім'я {index}", "last_name": "",
                                 "about": f"Рекрутер {index}", "username": f"user_{index}", "premium": False,
                                 "photos": [], "photo_id": None}
                         for index, phone in enumerate(phones, 1)}
        self.updates, self.reject, self.flood, self.gate = [], set(), set(), None
        self.next_photo = 500

    async def read_own_profile(self, phone):
        if self.gate is not None:
            await self.gate.wait()
        if phone in self.flood:
            raise DialogSyncError("rate_limit", 120, scope="account")
        row = self.profiles[phone]
        return OwnProfile(row["user_id"], row["first_name"], row["last_name"], row["about"], row["username"],
                          row["premium"], row["photo_id"])

    async def update_own_profile(self, phone, *, first_name=None, last_name=None, about=None):
        self.updates.append((phone, first_name, last_name, about))
        if phone in self.reject:
            raise ProfileRejected("about_rejected")
        for field, value in (("first_name", first_name), ("last_name", last_name), ("about", about)):
            if value is not None:
                self.profiles[phone][field] = value

    async def add_profile_photo(self, phone, path):
        self.next_photo += 1
        self.profiles[phone]["photos"].append(self.next_photo)
        self.profiles[phone]["photo_id"] = self.next_photo
        return self.next_photo

    async def has_profile_photo(self, phone, photo_id):
        return photo_id in self.profiles[phone]["photos"]

    async def remove_added_photo(self, phone, photo_id):
        row = self.profiles[phone]
        if photo_id not in row["photos"]:
            return False
        row["photos"].remove(photo_id)
        row["photo_id"] = row["photos"][-1] if row["photos"] else None
        return True


class FakeAuthors:
    SourceUnavailable = SourceUnavailable

    def __init__(self):
        self.histories, self.calls, self.admins, self.gate = {}, [], {}, None
        self.sources, self.unavailable, self.resolved = {}, {}, []

    async def resolve_author_source(self, phone, username):
        self.resolved.append(username)
        return self.sources.get(username, AuthorSource("not_found"))

    async def read_chat_admin_ids(self, phone, chat_id):
        return self.admins.get(chat_id)

    async def read_parser_authors_page(self, phone, chat_id, cursor, limit, *, before):
        self.calls.append((chat_id, cursor, limit))
        if self.gate is not None:
            await self.gate.wait()
        if chat_id in self.unavailable:
            raise SourceUnavailable(self.unavailable[chat_id])
        history = [row for row in self.histories[chat_id] if before is None or row.date < before]
        history.sort(key=lambda row: row.message_id, reverse=True)
        if cursor:
            history = [row for row in history if row.message_id < cursor]
        return history[:limit]


class FakePairs:
    """Два власні акаунти: відправник змінює таймер, отримувач бачить службові події."""
    ProfileRejected = ProfileRejected
    PeerUnavailable = PeerUnavailable

    def __init__(self):
        self.users = {"380000000001": (1001, "sender_one"), "380000000002": (1002, "recipient_two")}
        self.ttl, self.history, self.dialog, self.events = 0, False, False, []
        self.deliver, self.fail_observe, self.fail_restore, self.calls = True, False, False, []

    def ttl_supported(self):
        return True

    async def read_own_profile(self, phone):
        user_id, username = self.users[phone]
        return OwnProfile(user_id, "Name", "", "", username, False, None)

    async def read_sender_state(self, phone, username, user_id):
        self.calls.append(("read_sender", phone))
        return {"has_history": self.history, "last_message_id": None, "ttl": self.ttl, "ttl_known": True}

    async def set_pair_ttl(self, phone, username, user_id, period):
        self.calls.append(("set_ttl", period))
        if period == 0 and self.fail_restore:
            raise RuntimeError("network")
        self.ttl = period
        message_id = len(self.events) + 10
        if self.deliver:
            self.dialog = True
            self.events.append({"id": message_id, "at": NOW.isoformat(), "period": period, "out": False})
        return {"accepted": True, "message_id": message_id}

    async def observe_pair(self, phone, peer_user_id, *, min_id=0, dialogs_limit=100):
        self.calls.append(("observe", min_id))
        if self.fail_observe and self.ttl:
            raise RuntimeError("observe failed")
        return {"dialog_count": 5 + int(self.dialog), "present": self.dialog,
                "events": [row for row in self.events if row["id"] > min_id], "top_message_id": None}


def author(chat_id, message_id, date, author_id, kind="user", username=None):
    return ParserAuthorMessage(chat_id, message_id, date.replace(tzinfo=timezone.utc), author_id, kind, username)


class OperationsCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{(self.directory / 'ops.db').as_posix()}")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        for target, value in ((account_operations, ("PACE", 0)), (message_authors, ("PAGE_PACE", 0)),
                              (priming, ("OBSERVE_DELAY", 0)), (account_profiles, ("PHOTO_DIR", self.directory / "p"))):
            self.enterContext(patch.object(target, value[0], value[1]))
        self.enterContext(patch("telegram_service.TelegramClient", NoNetwork))
        self.enterContext(patch("telegram_account_ops.telegram_service.TelegramClient", NoNetwork))
        self.runner = OperationRunner(self.sessions)
        self.addAsyncCleanup(self.runner.close)

        async def get_db():
            async with self.sessions() as db:
                yield db

        self.get_db = get_db
        self.profiles = FakeProfiles([f"38000000{index:04}" for index in range(1, 21)])
        self.authors = FakeAuthors()
        self.pairs = FakePairs()
        app = FastAPI()
        app.include_router(account_profiles_router(get_db, self.runner, adapter=self.profiles))
        app.include_router(message_authors_router(get_db, self.runner, adapter=self.authors))
        app.include_router(priming_router(get_db, self.runner, adapter=self.pairs))
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(self.client.aclose)
        async with self.sessions() as db:
            for index in range(1, 21):
                db.add(TelegramAccount(id=index, name=f"Chat-{index}", phone=f"38000000{index:04}",
                                       username=f"local_{index}", status="connected", enabled=True))
            await db.commit()

    async def wait(self, base, job_id, until=("ready", "completed", "stopped", "paused", "failed", "interrupted")):
        for _ in range(500):
            job = (await self.client.get(f"{base}/jobs/{job_id}")).json()
            if job["status"] in until and not job["active"]:
                return job
            await asyncio.sleep(0.01)
        self.fail(f"Завдання {job_id} не завершилося: {job}")

    async def items(self, base, job_id):
        return {row["account_id"] if base.endswith("profiles") else row["key"]: row
                for row in (await self.client.get(f"{base}/jobs/{job_id}/items")).json()}


class ProfileTests(OperationsCase):
    base = "/api/account-profiles"

    async def preview(self, ids, key=None, **spec):
        response = await self.client.post(f"{self.base}/preview", json={
            "account_ids": ids, "spec": spec, **({"request_key": key} if key else {})})
        self.assertEqual(response.status_code, 201, response.text)
        return await self.wait(self.base, response.json()["id"])

    async def apply(self, job_id, key=None):
        response = await self.client.post(f"{self.base}/jobs/{job_id}/apply",
                                          json={"confirm": True, **({"request_key": key} if key else {})})
        self.assertEqual(response.status_code, 200, response.text)
        return await self.wait(self.base, job_id)

    async def test_five_of_twenty_changes_only_selected_and_repeat_does_not_duplicate_url(self):
        before = {phone: dict(row) for phone, row in self.profiles.profiles.items()}
        selected = [2, 5, 7, 11, 19]
        job = await self.preview(selected, key="preview-0001", change_about=True, about="Набір у команду",
                                 channel_url=URL)
        self.assertEqual((job["status"], job["counts"]), ("ready", {"ready": 5}))
        again = await self.client.post(f"{self.base}/preview", json={
            "account_ids": selected, "spec": {"change_about": True}, "request_key": "preview-0001"})
        self.assertEqual(again.json()["id"], job["id"], "подвійний клік не створює друге завдання")
        rows = await self.items(self.base, job["id"])
        self.assertEqual(rows[5]["data"]["changes"]["about"],
                         {"before": "Рекрутер 5", "after": f"Набір у команду\n{URL}"})
        done = await self.apply(job["id"])
        second = await self.client.post(f"{self.base}/jobs/{job['id']}/apply", json={"confirm": True})
        self.assertEqual((done["status"], done["counts"], second.status_code), ("completed", {"done": 5}, 200))
        self.assertEqual(len(self.profiles.updates), 5, "повторне застосування не запускає друге завдання")
        for index, phone in enumerate(self.profiles.profiles, 1):
            row = self.profiles.profiles[phone]
            if index in selected:
                self.assertEqual(row["about"], f"Набір у команду\n{URL}")
            else:
                self.assertEqual(row, before[phone], "решта 15 акаунтів не змінюються")
            self.assertEqual(row["username"], before[phone]["username"])
        self.assertTrue(all(update[1] is None and update[2] is None for update in self.profiles.updates),
                        "ім'я й прізвище без прапорця не надсилаються")
        repeat = await self.preview(selected, change_about=True, mode="append", about="Набір у команду",
                                    channel_url=URL)
        self.assertEqual(repeat["counts"], {"skipped": 5}, "повтор не дублює посилання")
        self.assertEqual(self.profiles.profiles["380000000005"]["about"].count(URL), 1)

    async def test_partial_error_is_visible_and_text_is_never_truncated(self):
        self.profiles.reject.add("380000000002")
        long_text = "Довгий опис " * 8
        job = await self.preview([1, 2, 3], change_about=True, about="Коротко", channel_url=URL)
        done = await self.apply(job["id"])
        self.assertEqual(done["counts"], {"done": 2, "failed": 1})
        rows = await self.items(self.base, job["id"])
        self.assertEqual((rows[2]["status"], rows[2]["reason"]), ("failed", "about_rejected"))
        invalid = await self.preview([4], change_about=True, about=long_text)
        row = (await self.items(self.base, invalid["id"]))[4]
        self.assertEqual((row["status"], row["data"]["problems"][0]["code"]), ("failed", "about_too_long"))
        self.assertEqual(row["data"]["changes"]["about"]["after"], long_text.strip(), "текст не обрізається")
        refused = await self.client.post(f"{self.base}/jobs/{invalid['id']}/apply", json={"confirm": True})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self.profiles.profiles["380000000004"]["about"], "Рекрутер 4")

    async def test_link_only_replaces_selected_old_link_and_reports_missing(self):
        old = "https://t.me/old_channel"
        self.profiles.profiles["380000000001"]["about"] = f"Перший рядок\n{old}\nТретій"
        job = await self.preview([1, 2], change_about=True, mode="link_only", old_url=old, channel_url=URL)
        rows = await self.items(self.base, job["id"])
        self.assertEqual(rows[1]["data"]["changes"]["about"]["after"], f"Перший рядок\n{URL}\nТретій")
        self.assertEqual((rows[2]["status"], rows[2]["reason"]), ("failed", "old_link_missing"))
        empty = await self.client.post(f"{self.base}/preview", json={"account_ids": [1], "spec": {}})
        self.assertEqual(empty.status_code, 422, "без прапорців нічого не змінюється")
        bad = await self.client.post(f"{self.base}/preview", json={
            "account_ids": [1], "spec": {"change_about": True, "channel_url": "http://evil.example"}})
        self.assertEqual(bad.status_code, 422)

    async def test_empty_values_do_not_clear_and_names_use_own_flags(self):
        job = await self.preview([1], change_about=True, about="", change_last_name=True, last_name="")
        self.assertEqual(job["counts"], {"skipped": 1})
        cleared = await self.preview([1], change_last_name=True, last_name="", clear_last_name=True,
                                     change_first_name=True, first_name="Олена",
                                     exceptions={"1": {"first_name": "Марта"}})
        changes = (await self.items(self.base, cleared["id"]))[1]["data"]["changes"]
        self.assertEqual(changes, {"first_name": {"before": "Ім'я 1", "after": "Марта"}})
        no_name = await self.preview([2], change_first_name=True, first_name="")
        self.assertEqual(no_name["counts"], {"skipped": 1}, "порожнє ім'я не стирає наявне")
        only_override = await self.preview([2, 3], change_first_name=True, first_name="",
                                           exceptions={"3": {"first_name": "Ірина"}})
        rows = await self.items(self.base, only_override["id"])
        self.assertEqual((rows[2]["status"], rows[3]["data"]["changes"]["first_name"]["after"]), ("skipped", "Ірина"))

    async def test_restore_keeps_later_edits_and_profile_change_requires_new_preview(self):
        job = await self.preview([1, 2, 3], change_about=True, about="Нова роль", channel_url=URL)
        self.profiles.profiles["380000000003"]["about"] = "Змінено вручну після перегляду"
        done = await self.apply(job["id"])
        rows = await self.items(self.base, job["id"])
        self.assertEqual((rows[3]["status"], rows[3]["reason"]), ("needs_preview", "profile_changed"))
        self.assertEqual(done["counts"], {"done": 2, "needs_preview": 1})
        self.assertEqual(rows[1]["data"]["snapshot"], {"about": "Рекрутер 1"})
        self.profiles.profiles["380000000002"]["about"] = "Пізніша правка власниці"
        restore = await self.client.post(f"{self.base}/jobs/{job['id']}/restore", json={"confirm": True})
        self.assertEqual(restore.status_code, 201, restore.text)
        restore_job = await self.wait(self.base, restore.json()["id"])
        restore_rows = await self.items(self.base, restore_job["id"])
        self.assertEqual((restore_rows[2]["status"], restore_rows[2]["data"]["problems"][0]["code"]),
                         ("conflict", "later_edit"))
        await self.apply(restore_job["id"])
        self.assertEqual(self.profiles.profiles["380000000001"]["about"], "Рекрутер 1")
        self.assertEqual(self.profiles.profiles["380000000002"]["about"], "Пізніша правка власниці")
        self.assertEqual(self.profiles.profiles["380000000003"]["about"], "Змінено вручну після перегляду")

    async def test_photo_validation_restore_and_no_duplicate(self):
        self.assertEqual((await self.client.post(f"{self.base}/photos", content=b"plain text")).status_code, 415)
        self.assertEqual((await self.client.post(f"{self.base}/photos", content=png(40, 40))).status_code, 422)
        uploaded = await self.client.post(f"{self.base}/photos", content=png())
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        photo = uploaded.json()["id"]
        self.assertEqual((await self.client.get(f"{self.base}/photos/{photo}")).status_code, 200)
        self.profiles.profiles["380000000001"]["photos"] = [77]
        self.profiles.profiles["380000000001"]["photo_id"] = 77
        job = await self.preview([1], change_photo=True, photo_id=photo)
        await self.apply(job["id"])
        row = self.profiles.profiles["380000000001"]
        self.assertEqual(row["photos"], [77, 501], "попереднє фото не видаляється")
        repeat = await self.preview([1], change_photo=True, photo_id=photo)
        self.assertEqual(repeat["counts"], {"skipped": 1}, "те саме фото не додається вдруге")
        restore = await self.client.post(f"{self.base}/jobs/{job['id']}/restore", json={"confirm": True})
        restore_job = await self.wait(self.base, restore.json()["id"])
        await self.apply(restore_job["id"])
        self.assertEqual(row["photos"], [77])

    async def test_flood_wait_busy_account_pause_and_restart(self):
        self.profiles.flood.add("380000000002")
        async with self.sessions() as db:
            db.add(CoordinatorTask(task_type="sync", status="running", account_id=3, priority=1, created_at=NOW))
            await db.commit()
        job = await self.preview([1, 3, 2, 4], change_about=True, about="Текст")
        self.assertEqual((job["status"], job["reason"]), ("paused", "flood_wait"))
        rows = await self.items(self.base, job["id"])
        self.assertEqual((rows[3]["status"], rows[3]["reason"]), ("skipped", "account_busy"))
        self.assertEqual((rows[2]["status"], rows[2]["reason"]), ("failed", "flood_wait"))
        self.assertEqual(rows[4]["status"], "pending", "інший акаунт не підміняє обмежений")
        async with self.sessions() as db:
            restriction = await db.get(CoordinatorRestriction, ("account", 2, ""))
            self.assertEqual(restriction.reason, "rate_limit")
        resumed = await self.client.post(f"{self.base}/jobs/{job['id']}/resume")
        self.assertEqual(resumed.status_code, 200)
        final = await self.wait(self.base, job["id"])
        self.assertEqual(final["status"], "ready")
        # Аварійний перезапуск під час застосування: результат невідомий -> потрібен повторний перегляд.
        self.profiles.gate = asyncio.Event()
        await self.client.post(f"{self.base}/jobs/{job['id']}/apply", json={"confirm": True})
        await asyncio.sleep(0.05)
        paused = await self.client.post(f"{self.base}/jobs/{job['id']}/pause")
        self.assertEqual(paused.json()["status"], "paused")
        await self.runner.close()
        async with self.sessions() as db:
            job_row = await db.get(AccountOperationJob, job["id"])
            job_row.status = "running"
            await db.commit()
        self.assertEqual(await recover_operations(self.sessions), 1)
        async with self.sessions() as db:
            job_row = await db.get(AccountOperationJob, job["id"])
            states = {row.account_id: row.status for row in await db.scalars(
                select(AccountOperationItem).where(AccountOperationItem.job_id == job["id"]))}
        self.assertEqual(job_row.status, "interrupted")
        self.assertEqual(states[1], "needs_preview")


    async def test_twenty_of_hundred_direct_multiline_bio_languages_emoji_and_link(self):
        async with self.sessions() as db:
            for index in range(21, 101):
                db.add(TelegramAccount(id=index, name=f"Chat-{index}", phone=f"38000000{index:04}",
                                       username=f"local_{index}", status="connected", enabled=True))
            await db.commit()
        self.profiles = FakeProfiles([f"38000000{index:04}" for index in range(1, 101)])
        app = FastAPI()
        app.include_router(account_profiles_router(self.get_db, self.runner, adapter=self.profiles))
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(self.client.aclose)
        before = {phone: dict(row) for phone, row in self.profiles.profiles.items()}
        bio = "Робота в Європі 🇪🇺\nРабота в Европе"
        selected = list(range(31, 51))
        job = await self.preview(selected, change_about=True, about=bio, channel_url="@vocation_euu")
        self.assertEqual(job["counts"], {"ready": 20})
        row = (await self.items(self.base, job["id"]))[31]["data"]["changes"]["about"]
        self.assertEqual(row["after"], f"{bio}\n{URL}", "посилання з @ нормалізується й додається окремим рядком")
        self.assertEqual(account_profiles.utf16_len("🇪🇺"), 4, "емодзі рахуються як у Telegram (UTF-16)")
        done = await self.apply(job["id"])
        self.assertEqual(done["counts"], {"done": 20})
        changed = [phone for phone, row in self.profiles.profiles.items() if row != before[phone]]
        self.assertEqual(sorted(changed), [f"38000000{index:04}" for index in selected], "змінено рівно 20 із 100")
        for phone in changed:
            self.assertEqual(self.profiles.profiles[phone]["about"], f"{bio}\n{URL}")
            self.assertEqual((self.profiles.profiles[phone]["first_name"], self.profiles.profiles[phone]["username"]),
                             (before[phone]["first_name"], before[phone]["username"]), "інші поля не змінюються")
        for raw in ("t.me/vocation_euu", "https://t.me/vocation_euu/", "http://t.me/vocation_euu"):
            self.assertEqual(account_profiles.check_url(raw), URL)
        for bad in ("https://evil.example/vocation_euu", "@+invite_hash1", "vocation euu"):
            with self.assertRaises(ValueError):
                account_profiles.check_url(bad)
        no_link = await self.preview([1], change_about=True, about="Лише текст", channel_url=URL, link_append=False)
        self.assertEqual((await self.items(self.base, no_link["id"]))[1]["data"]["changes"]["about"]["after"],
                         "Лише текст", "без перемикача посилання в кінець не додається")

    async def test_mixed_premium_limits_are_checked_per_account(self):
        self.profiles.profiles["380000000002"]["premium"] = True
        text = "а" * 100
        job = await self.preview([1, 2], change_about=True, about=text)
        rows = await self.items(self.base, job["id"])
        self.assertEqual((rows[1]["status"], rows[1]["data"]["problems"][0]),
                         ("failed", {"field": "about", "code": "about_too_long", "length": 100, "limit": 70}))
        self.assertEqual(rows[2]["status"], "ready", "Premium-акаунт має ліміт 140")
        self.assertEqual(rows[1]["data"]["changes"]["about"]["after"], text, "текст не обрізається")

    async def test_individual_overrides_for_two_of_five(self):
        job = await self.preview([1, 2, 3, 4, 5], change_about=True, about="Загальний опис",
                                 exceptions={"2": {"about": "Власний опис 2"}, "4": {"about": "Власний опис 4"},
                                             "5": {"skip": True}})
        rows = await self.items(self.base, job["id"])
        afters = {key: (row["data"].get("changes", {}).get("about") or {}).get("after") for key, row in rows.items()}
        self.assertEqual(afters, {1: "Загальний опис", 2: "Власний опис 2", 3: "Загальний опис",
                                  4: "Власний опис 4", 5: None})
        self.assertEqual(rows[5]["status"], "skipped")

    async def test_templates_save_load_update_and_survive_restart(self):
        created = await self.client.post(f"{self.base}/templates", json={
            "name": "Рекрутер ЄС", "about": "Допомагаю з роботою", "channel_url": "t.me/vocation_euu",
            "first_name": "Олена", "last_name": "", "mode": "append", "link_append": False})
        self.assertEqual(created.status_code, 201, created.text)
        template = created.json()
        self.assertEqual((template["channel_url"], template["first_name"], template["last_name"], template["mode"],
                          template["link_append"]), (URL, "Олена", None, "append", False))
        self.assertEqual((await self.client.post(f"{self.base}/templates", json={"name": "Рекрутер ЄС"})).status_code, 409)
        updated = await self.client.put(f"{self.base}/templates/{template['id']}", json={
            "name": "Рекрутер ЄС", "about": "Оновлений опис", "mode": "replace"})
        self.assertEqual(updated.json()["about"], "Оновлений опис")
        restarted = FastAPI()  # новий екземпляр застосунку на тій самій базі
        restarted.include_router(account_profiles_router(self.get_db, OperationRunner(self.sessions), adapter=self.profiles))
        async with AsyncClient(transport=ASGITransport(app=restarted), base_url="http://fixture") as client:
            loaded = (await client.get(f"{self.base}/templates")).json()
        self.assertEqual([(row["name"], row["about"]) for row in loaded], [("Рекрутер ЄС", "Оновлений опис")])
        self.assertEqual((await self.client.delete(f"{self.base}/templates/{template['id']}")).status_code, 204)

    async def test_read_cache_exclude_history_and_partial_restore(self):
        self.profiles.profiles["380000000003"]["premium"] = True
        read = await self.client.post(f"{self.base}/read", json={"account_ids": [1, 2, 3]})
        self.assertEqual(read.status_code, 201, read.text)
        await self.wait(self.base, read.json()["id"])
        self.assertEqual(self.profiles.updates, [], "читання нічого не змінює")
        cache = (await self.client.get(f"{self.base}/cache")).json()
        self.assertEqual((cache["1"]["about"], cache["3"]["premium"]), ("Рекрутер 1", True))
        job = await self.preview([1, 2, 3], change_about=True, about="Новий опис")
        rows = await self.items(self.base, job["id"])
        excluded = await self.client.post(f"{self.base}/jobs/{job['id']}/items/{rows[2]['id']}/exclude",
                                          json={"excluded": True})
        self.assertEqual(excluded.json()["counts"], {"ready": 2, "skipped": 1})
        await self.apply(job["id"])
        self.assertEqual(self.profiles.profiles["380000000002"]["about"], "Рекрутер 2", "виключений не змінюється")
        history = (await self.client.get(f"{self.base}/history")).json()
        self.assertEqual(history[0]["id"], job["id"])
        entry = {row["account_id"]: row for row in history[0]["rows"]}
        self.assertEqual((entry[1]["changes"]["about"], entry[1]["restorable"], entry[2]["restorable"]),
                         ({"before": "Рекрутер 1", "after": "Новий опис"}, True, False))
        self.assertEqual((await self.client.get(f"{self.base}/cache")).json()["1"]["about"], "Новий опис",
                         "кеш оновлено повторним читанням після зміни")
        restore = await self.client.post(f"{self.base}/jobs/{job['id']}/restore",
                                         json={"confirm": True, "account_ids": [3]})
        restore_job = await self.wait(self.base, restore.json()["id"])
        self.assertEqual(restore_job["counts"], {"ready": 1})
        await self.apply(restore_job["id"])
        self.assertEqual((self.profiles.profiles["380000000001"]["about"], self.profiles.profiles["380000000003"]["about"]),
                         ("Новий опис", "Рекрутер 3"), "відновлено лише вибраний акаунт")


class AuthorTests(OperationsCase):
    base = "/api/message-authors"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        start = NOW - timedelta(days=2)
        self.start_at = start
        self.authors.sources = {
            "work_warsaw": AuthorSource("available", -1001, "Робота Варшава", "work_warsaw", "supergroup"),
            "praca_krakow": AuthorSource("available", -1002, "Праця Краків", "praca_krakow", "supergroup"),
            "jobs_gdansk": AuthorSource("available", -1005, "Робота Гданськ", "jobs_gdansk", "supergroup"),
            "big_group": AuthorSource("available", -1004, "Велика група", "big_group", "supergroup"),
            "closed_group": AuthorSource("not_member", -1003, "Закрита група", "closed_group", "supergroup"),
            "news_channel": AuthorSource("channel", -1006, "Новини", "news_channel", "channel"),
        }
        self.authors.histories = {
            -1001: [author(-1001, 1, start - timedelta(hours=1), 7, username="early"),  # до періоду
                    author(-1001, 2, start, 7, username="anna_old"),  # межа початку входить; старе ім'я
                    author(-1001, 3, start + timedelta(hours=1), 8, username=None),
                    author(-1001, 4, start + timedelta(hours=2), None, kind="service"),
                    author(-1001, 5, start + timedelta(hours=3), None, kind="anonymous"),
                    author(-1001, 6, start + timedelta(hours=4), None, kind="channel"),
                    author(-1001, 7, start + timedelta(hours=5), 9, kind="bot", username="helper_bot"),
                    author(-1001, 8, NOW + timedelta(minutes=5), 7, username="anna")],  # після кінця
            -1002: [author(-1002, 1, start + timedelta(hours=6), 7, username="anna"),
                    author(-1002, 2, start + timedelta(hours=7), 7, username="anna"),
                    author(-1002, 3, start + timedelta(hours=8), 11, username="bob")],
            -1004: [author(-1004, number, start + timedelta(minutes=number), 100 + number % 7,
                           username=f"member_{number % 7}") for number in range(1, 231)],
            -1005: [],
        }
        self.authors.admins = {-1001: {8}, -1002: None}

    async def permit(self, chat_id, level):
        response = await self.client.put(f"{self.base}/sources/{chat_id}/permission", json={"level": level})
        self.assertEqual(response.status_code, 200, response.text)

    async def check(self, lines, account_id=1):
        response = await self.client.post(f"{self.base}/checks", json={"account_id": account_id, "sources": lines})
        self.assertEqual(response.status_code, 201, response.text)
        for _ in range(500):
            check = (await self.client.get(f"{self.base}/checks/{response.json()['id']}")).json()
            if check["status"] in ("completed", "paused", "stopped") and not check["active"]:
                return check
            await asyncio.sleep(0.01)
        self.fail("перевірка не завершилася")

    async def start(self, lines=("work_warsaw", "praca_krakow"), **extra):
        return await self.client.post(f"{self.base}/jobs", json={
            "account_id": 1, "sources": list(lines), "name": "Тест", **extra})

    def custom(self):
        return {"period": "custom", "since": self.start_at.replace(tzinfo=timezone.utc).isoformat(),
                "until": NOW.replace(tzinfo=timezone.utc).isoformat()}

    async def run_job(self, lines=("work_warsaw", "praca_krakow"), level="contacts", **extra):
        await self.check(list(lines))
        for name in lines:
            source = self.authors.sources.get(name)
            if source and source.status == "available":
                await self.permit(source.chat_id, level)
        response = await self.start(lines, **extra)
        self.assertEqual(response.status_code, 201, response.text)
        return await self.wait(self.base, response.json()["id"])

    async def rows(self, job_id, **params):
        return (await self.client.get(f"{self.base}/jobs/{job_id}/authors", params=params)).json()

    async def test_01_multiple_links_are_checked_by_account_without_joining(self):
        check = await self.check(["@work_warsaw", "https://t.me/praca_krakow", "t.me/closed_group",
                                  "news_channel", "http://t.me/missing_group"])
        states = {row["source"]: row["status"] for row in check["rows"]}
        self.assertEqual(states, {"work_warsaw": "available", "praca_krakow": "available",
                                  "closed_group": "not_member", "news_channel": "channel",
                                  "missing_group": "not_found"})
        self.assertEqual(check["counts"], {"available": 2, "unavailable": 3, "pending": 0, "invalid": 0})
        async with self.sessions() as db:
            chat = await db.get(TelegramChat, -1001)
        self.assertEqual(chat.title, "Робота Варшава", "група може бути відсутньою в каталозі до перевірки")

    async def test_02_duplicate_sources_are_normalized(self):
        parsed = (await self.client.post(f"{self.base}/sources/parse", json={"account_id": 1, "sources": [
            "@Work_Warsaw", "https://t.me/work_warsaw", "  t.me/WORK_WARSAW/15  ", "work_warsaw", "",
            "https://t.me/s/praca_krakow"]})).json()
        self.assertEqual((parsed["total"], parsed["unique"], parsed["duplicates"], parsed["invalid"]), (5, 2, 3, 0))
        check = await self.check(["@Work_Warsaw", "https://t.me/work_warsaw"])
        self.assertEqual([row["source"] for row in check["rows"]], ["work_warsaw"])
        self.assertEqual(self.authors.resolved, ["work_warsaw"], "дублікат не перевіряється вдруге")

    async def test_03_invalid_sources_are_reported_not_sent(self):
        parsed = (await self.client.post(f"{self.base}/sources/parse", json={"account_id": 1, "sources": [
            "https://example.com/group", "t.me/+AbCdEfGhIjKl", "ab", "bad name", "https://t.me/joinchat/xyz"]})).json()
        self.assertEqual([item["error"] for item in parsed["items"]],
                         ["unsupported", "invite", "invalid", "invalid", "invite"])
        only_invalid = await self.client.post(f"{self.base}/checks", json={"account_id": 1, "sources": ["ab"]})
        self.assertEqual(only_invalid.status_code, 422)
        check = await self.check(["work_warsaw", "t.me/+AbCdEfGhIjKl"])
        self.assertEqual((check["counts"]["invalid"], check["invalid"][0]["error"]), (1, "invite"))
        self.assertEqual(self.authors.resolved, ["work_warsaw"])

    async def test_04_full_history_pages_without_hidden_limit(self):
        job = await self.run_job(("big_group",))
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        self.assertEqual((summary["messages_read"], summary["authors"]), (230, 7))
        self.assertEqual(summary["chats"][0]["history"], "complete")
        self.assertEqual(len([call for call in self.authors.calls if call[0] == -1004]), 5, "5 сторінок по 50")
        self.authors.histories[-1004] = [row for row in self.authors.histories[-1004] if row.message_id >= 40]
        partial = await self.run_job(("big_group",))
        chat = (await self.client.get(f"{self.base}/jobs/{partial['id']}/summary")).json()["chats"][0]
        self.assertEqual(chat["history"], "partial", "неповну історію показано з причиною")
        self.assertTrue(chat["oldest_at"])
        limited = await self.run_job(("big_group",), max_messages=60)
        self.assertEqual((await self.client.get(f"{self.base}/jobs/{limited['id']}/summary")).json()["messages_read"], 60)

    async def test_05_date_filtering_bounds(self):
        job = await self.run_job(("work_warsaw",), **self.custom())
        names = {row["username"] for row in (await self.rows(job["id"], exclude_bots=False))["rows"]}
        self.assertNotIn("early", names, "повідомлення до періоду не враховуються")
        self.assertIn("anna_old", names, "межа початку входить у період")
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        self.assertEqual(summary["messages_read"], 6, "повідомлення після кінця не читаються як частина періоду")
        reversed_dates = await self.start(("work_warsaw",), period="custom",
                                          since=NOW.replace(tzinfo=timezone.utc).isoformat(),
                                          until=(NOW - timedelta(days=1)).replace(tzinfo=timezone.utc).isoformat())
        self.assertEqual(reversed_dates.status_code, 422)
        naive = await self.start(("work_warsaw",), period="custom", since="2026-12-01T00:00:00",
                                 until="2026-12-02T00:00:00")
        self.assertEqual(naive.status_code, 422, "дата без часового поясу не приймається")
        week = await self.run_job(("work_warsaw",), period="7d")
        week_summary = (await self.client.get(f"{self.base}/jobs/{week['id']}/summary")).json()
        self.assertEqual(week_summary["messages_read"], 7, "за 7 днів входить і повідомлення до власного періоду")

    async def test_06_only_senders_are_authors_and_skips_are_counted(self):
        job = await self.run_job(("work_warsaw",), **self.custom())
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        self.assertEqual({key: summary["skipped"][key] for key in ("service", "anonymous", "channel")},
                         {"service": 1, "anonymous": 1, "channel": 1})
        self.assertEqual(summary["authors"], 2, "службові, анонімні й канальні дописи та боти не є авторами")

    async def test_07_same_author_in_three_groups_is_one_row(self):
        day = NOW - timedelta(hours=10)
        for chat_id, count in ((-1001, 15), (-1002, 8), (-1005, 3)):
            self.authors.histories[chat_id] = [author(chat_id, number, day + timedelta(minutes=number), 555,
                                                      username="author_x") for number in range(1, count + 1)]
        job = await self.run_job(("work_warsaw", "praca_krakow", "jobs_gdansk"))
        result = await self.rows(job["id"])
        self.assertEqual(result["total"], 1)
        row = result["rows"][0]
        self.assertEqual((row["username"], row["chats"], row["messages"]), ("author_x", 3, 26))
        self.assertEqual(sorted(entry["messages"] for entry in row["per_chat"]), [3, 8, 15])
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        self.assertEqual((summary["authors"], summary["duplicates_removed"]), (1, 2))
        split = await self.rows(job["id"], dedupe=False)
        self.assertEqual(split["total"], 3, "без дедуплікації — рядок на кожен чат")

    async def test_08_missing_username_and_username_change(self):
        job = await self.run_job(("work_warsaw", "praca_krakow"), **self.custom())
        rows = {row["username"]: row for row in (await self.rows(job["id"]))["rows"]}
        self.assertIn(None, rows, "автор без username лишається в статистиці")
        self.assertNotIn("anna_old", rows, "нове ім'я замінює старе для тієї самої особи")
        self.assertEqual((rows["anna"]["messages"], rows["anna"]["chats"]), (3, 2))
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        self.assertEqual((summary["with_username"], summary["without_username"]), (2, 1))
        only = await self.rows(job["id"], only_username=True)
        self.assertNotIn(None, {row["username"] for row in only["rows"]})

    async def test_09_bot_filtering(self):
        job = await self.run_job(("work_warsaw",), **self.custom())
        self.assertNotIn("helper_bot", {row["username"] for row in (await self.rows(job["id"]))["rows"]},
                         "боти типово виключені")
        with_bots = await self.rows(job["id"], exclude_bots=False)
        self.assertIn("helper_bot", {row["username"] for row in with_bots["rows"]})
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        self.assertEqual((summary["bots"], summary["bots_excluded"]), (1, 1))

    async def test_10_admin_filtering_keeps_unknown_status(self):
        job = await self.run_job(("work_warsaw", "praca_krakow"), filters={"exclude_admins": True}, **self.custom())
        rows = (await self.rows(job["id"]))["rows"]
        self.assertNotIn(None, {row["username"] for row in rows}, "адміністратор (id 8) виключений")
        self.assertIn("bob", {row["username"] for row in rows}, "невідомий статус не виключається")
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        self.assertEqual({row["chat_id"]: row["admin_status"] for row in summary["chats"]},
                         {-1001: "known", -1002: "unknown"})

    async def test_11_pause_and_resume(self):
        await self.check(["work_warsaw", "praca_krakow"])
        await self.permit(-1001, "contacts")
        await self.permit(-1002, "contacts")
        self.authors.gate = asyncio.Event()
        job_id = (await self.start()).json()["id"]
        await asyncio.sleep(0.05)
        self.assertEqual((await self.client.post(f"{self.base}/jobs/{job_id}/pause")).status_code, 200)
        self.authors.gate.set()
        self.assertEqual((await self.wait(self.base, job_id))["status"], "paused")
        self.assertEqual((await self.client.post(f"{self.base}/jobs/{job_id}/resume")).status_code, 200)
        self.assertEqual((await self.wait(self.base, job_id))["status"], "completed")
        self.assertEqual((await self.client.post(f"{self.base}/jobs/{job_id}/stop")).status_code, 409)

    async def test_12_restart_recovery_continues_without_doubling(self):
        await self.check(["big_group"])
        await self.permit(-1004, "contacts")
        self.authors.gate = asyncio.Event()
        job_id = (await self.start(("big_group",))).json()["id"]
        await asyncio.sleep(0.05)
        await self.runner.close()  # аварійне завершення процесу посеред читання
        self.assertEqual(await recover_operations(self.sessions), 1)
        self.assertEqual((await self.client.get(f"{self.base}/jobs/{job_id}")).json()["status"], "interrupted")
        self.authors.gate.set()
        async with self.sessions() as db:  # одна сторінка вже була записана до збою
            item = await db.scalar(select(AccountOperationItem).where(AccountOperationItem.job_id == job_id))
            item.data = {**item.data, "cursor": 0}
            await db.commit()
        self.assertEqual((await self.client.post(f"{self.base}/jobs/{job_id}/resume")).status_code, 200)
        done = await self.wait(self.base, job_id)
        self.assertEqual(done["status"], "completed")
        async with self.sessions() as db:
            stored = await db.scalar(select(func.count()).select_from(MessageAuthorRecord).where(
                MessageAuthorRecord.job_id == job_id))
        self.assertEqual(stored, 230, "повторні сторінки не подвоюють повідомлення")

    async def test_13_txt_export_format(self):
        job = await self.run_job(("work_warsaw", "praca_krakow"), **self.custom())
        response = await self.client.get(f"{self.base}/jobs/{job['id']}/authors.txt")
        self.assertEqual(response.status_code, 200)
        self.assertIn("charset=utf-8", response.headers["content-type"])
        self.assertEqual(response.content.decode("utf-8"), "@anna\n@bob", "без нумерації, повторів і порожніх рядків")

    async def test_14_csv_export_for_excel(self):
        job = await self.run_job(("work_warsaw", "praca_krakow"), **self.custom())
        response = await self.client.get(f"{self.base}/jobs/{job['id']}/authors.csv")
        text = response.content.decode("utf-8")
        self.assertTrue(text.startswith("\ufeff№;Username;Повідомлень;Кількість чатів;"), text[:80])
        self.assertIn("\r\n1;anna;3;2;", text)
        self.assertNotIn("helper_bot", text)
        self.assertEqual((csv_cell("=HYPERLINK(1)"), csv_cell("+1"), csv_cell("anna")), ("'=HYPERLINK(1)", "'+1", "anna"))

    async def test_15_authorization_is_enforced_on_server(self):
        unchecked = await self.start(("work_warsaw",))
        self.assertEqual(unchecked.status_code, 409, "без перевірки доступу завдання не створюється")
        await self.check(["work_warsaw", "praca_krakow", "closed_group"])
        await self.permit(-1001, "stats")
        denied = await self.start(("work_warsaw", "praca_krakow"))
        self.assertEqual(denied.status_code, 403, "дозвіл перевіряється на сервері для прямого API")
        self.assertIn("Праця Краків", denied.json()["detail"])
        not_member = await self.start(("closed_group",))
        self.assertEqual(not_member.status_code, 422, "без членства в групі читання не виконується")
        other_account = await self.client.post(f"{self.base}/jobs", json={"account_id": 2, "sources": ["work_warsaw"]})
        self.assertEqual(other_account.status_code, 409, "перевірка одного акаунта не діє для іншого")
        job = await self.wait(self.base, (await self.start(("work_warsaw",), **self.custom())).json()["id"])
        self.assertEqual(((await self.rows(job["id"]))["mode"], (await self.rows(job["id"]))["rows"]), ("stats", []))
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        self.assertEqual((summary["mode"], summary["authors"], summary["exportable"]), ("stats", 2, 0))
        for suffix in ("txt", "csv"):
            self.assertEqual((await self.client.get(f"{self.base}/jobs/{job['id']}/authors.{suffix}")).status_code, 403)
        async with self.sessions() as db:
            names = set(await db.scalars(select(MessageAuthorRecord.username).where(
                MessageAuthorRecord.job_id == job["id"])))
        self.assertEqual(names, {None}, "для «лише статистики» username не зберігається")

    async def test_16_partial_source_failure_and_retry(self):
        self.authors.unavailable = {-1002: "private"}
        job = await self.run_job(("work_warsaw", "praca_krakow"), **self.custom())
        self.assertEqual(job["counts"], {"done": 1, "failed": 1})
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        failed = next(row for row in summary["chats"] if row["chat_id"] == -1002)
        self.assertEqual((failed["status"], failed["reason"], summary["chats_failed"]), ("failed", "source_private", 1))
        self.authors.unavailable = {}
        retried = await self.client.post(f"{self.base}/jobs/{job['id']}/retry-failed")
        self.assertEqual(retried.status_code, 200, retried.text)
        final = await self.wait(self.base, job["id"])
        self.assertEqual(final["counts"], {"done": 2})
        self.assertEqual((await self.client.post(f"{self.base}/jobs/{job['id']}/retry-failed")).status_code, 409)
        await self.check(["work_warsaw", "closed_group"])
        partial = await self.start(("work_warsaw", "closed_group"), **self.custom())
        self.assertEqual(partial.status_code, 201, "недоступне джерело виключається, решта працює")
        self.assertEqual(partial.json()["payload"]["excluded"][0]["status"], "not_member")
        await self.wait(self.base, partial.json()["id"])


class AuthorProjectionTests(unittest.IsolatedAsyncioTestCase):
    def message(self, **fields):
        base = {"id": 5, "date": NOW, "action": None, "from_id": None, "sender": None, "fwd_from": None,
                "entities": [], "message": "текст"}
        return SimpleNamespace(**{**base, **fields})

    def test_author_is_sender_not_mention_forward_or_quote(self):
        from telethon.tl.types import MessageActionChatAddUser, PeerChannel, PeerUser, User
        sender = User(id=42, username="real_author", bot=False)
        forwarded = self.message(from_id=PeerUser(42), sender=sender,
                                 fwd_from=SimpleNamespace(from_id=PeerUser(99), from_name="Інша людина"),
                                 entities=[SimpleNamespace(user_id=77)], reply_to=SimpleNamespace(reply_to_msg_id=1))
        row = message_author(-1001, forwarded)
        self.assertEqual((row.author_id, row.username, row.author_kind), (42, "real_author", "user"))
        self.assertEqual(message_author(-1001, self.message(action=MessageActionChatAddUser([1]))).author_kind,
                         "service")
        self.assertEqual(message_author(-1001, self.message(from_id=PeerChannel(555))).author_kind, "channel")
        self.assertEqual(message_author(-1001, self.message()).author_kind, "anonymous")
        bot = User(id=43, username="helper_bot", bot=True)
        self.assertEqual(message_author(-1001, self.message(from_id=PeerUser(43), sender=bot)).author_kind, "bot")
        self.assertFalse(hasattr(row, "content"), "текст повідомлення не входить до проєкції")

    def test_source_resolution_never_treats_non_member_or_channel_as_available(self):
        from telethon.tl.types import Channel, ChatPhotoEmpty, User
        def channel(**flags):
            return Channel(id=777, title="Група", photo=ChatPhotoEmpty(), date=NOW, access_hash=1,
                           username="group_name", **flags)
        self.assertEqual(author_source_entity(channel(megagroup=True)).status, "available")
        self.assertEqual(author_source_entity(channel(megagroup=True, left=True)).status, "not_member")
        self.assertEqual(author_source_entity(channel(broadcast=True)).status, "channel")
        self.assertEqual(author_source_entity(User(id=5, username="person")).status, "not_group")
        self.assertEqual(author_source_entity(channel(megagroup=True)).chat_id, -1000000000777)

    async def test_page_limit_is_kept(self):
        with self.assertRaises(ValueError):
            await read_parser_authors_page("380000000001", -1001, 0, 51, before=NOW)


class PrimingTests(OperationsCase):
    base = "/api/priming"

    async def create(self, sender=1, recipient=2, key=None):
        response = await self.client.post(f"{self.base}/tests", json={
            "sender_id": sender, "recipient_id": recipient, **({"request_key": key} if key else {})})
        return response

    async def run_test(self):
        created = await self.create()
        self.assertEqual(created.status_code, 201, created.text)
        job = await self.wait(self.base, created.json()["id"])
        self.assertEqual(job["status"], "ready")
        refused = await self.client.post(f"{self.base}/tests/{job['id']}/run", json={"confirm": True})
        self.assertEqual(refused.status_code, 422, "без підтвердження попередження тест не запускається")
        started = await self.client.post(f"{self.base}/tests/{job['id']}/run",
                                         json={"confirm": True, "acknowledge_service_records": True})
        self.assertEqual(started.status_code, 200, started.text)
        job = await self.wait(self.base, job["id"])
        return job, (await self.items(self.base, job["id"]))["1:2"]

    async def test_simulation_is_default_offline_and_never_real(self):
        response = await self.client.post(f"{self.base}/simulations", json={
            "pairs": [["будь-хто", "@сторонній"], ["a", "b"]]})
        job = await self.wait(self.base, response.json()["id"])
        rows = await self.items(self.base, job["id"])
        self.assertEqual(job["counts"], {"done": 2})
        self.assertEqual({step["state"] for step in rows["0"]["data"]["steps"].values()}, {"simulated", "not_checked"})
        self.assertEqual(self.pairs.calls, [], "симуляція не звертається до Telegram")

    async def test_real_pair_confirms_both_events_and_restores_timer(self):
        job, item = await self.run_test()
        steps = item["data"]["steps"]
        self.assertEqual(item["status"], "done")
        self.assertEqual({key: steps[key]["state"] for key in priming.STEPS},
                         {"request_accepted": "yes", "dialog_visible": "yes", "enable_confirmed": "yes",
                          "disable_accepted": "yes", "disable_confirmed": "yes", "timer_restored": "yes",
                          "push": "not_checked"})
        self.assertEqual((steps["enable_confirmed"]["period"], steps["disable_confirmed"]["period"]), (86400, 0))
        self.assertEqual(self.pairs.ttl, 0)
        self.assertEqual(item["data"]["restore_state"], {"ttl": 0})
        repeat = await self.create()
        self.assertEqual(repeat.status_code, 409, "повторний тест тієї ж пари блокується на сервері")

    async def test_server_accepts_but_recipient_sees_nothing(self):
        self.pairs.deliver = False
        _, item = await self.run_test()
        steps = item["data"]["steps"]
        self.assertEqual((steps["request_accepted"]["state"], steps["dialog_visible"]["state"],
                          steps["enable_confirmed"]["state"], steps["disable_confirmed"]["state"]),
                         ("yes", "no", "no", "no"), "відповідь API не підтверджує доставку")

    async def test_failure_after_enable_restores_only_test_value(self):
        self.pairs.fail_observe = True
        job, item = await self.run_test()
        self.assertEqual((item["status"], item["data"]["steps"]["timer_restored"]["state"]), ("failed", "yes"))
        self.assertEqual(self.pairs.ttl, 0)

    async def test_failed_restore_shows_owner_action_and_reconcile_after_restart(self):
        self.pairs.fail_observe = self.pairs.fail_restore = True
        job, item = await self.run_test()
        self.assertEqual(item["status"], "restore_required")
        self.assertIn("Автовидалення", item["data"]["action"])
        self.assertEqual(self.pairs.ttl, 86400)
        refused = await self.client.post(f"{self.base}/jobs/{job['id']}/resume")
        self.assertIn(refused.status_code, (409,))
        self.pairs.fail_restore = False
        reconciled = await self.client.post(f"{self.base}/tests/{job['id']}/reconcile")
        self.assertEqual(reconciled.json()["results"][0]["result"], "restored")
        self.assertEqual(self.pairs.ttl, 0)

    async def test_restart_mid_test_requires_reconcile_without_rerun(self):
        created = await self.create()
        job = await self.wait(self.base, created.json()["id"])
        async with self.sessions() as db:
            item = await db.scalar(select(AccountOperationItem).where(AccountOperationItem.job_id == job["id"]))
            item.status, item.data = "running", {**item.data, "changed": True}
            (await db.get(AccountOperationJob, job["id"])).status = "running"
            await db.commit()
        self.pairs.ttl = 86400
        await recover_operations(self.sessions)
        item = (await self.items(self.base, job["id"]))["1:2"]
        self.assertEqual(item["status"], "needs_reconcile")
        set_calls = [call for call in self.pairs.calls if call[0] == "set_ttl"]
        self.assertEqual(set_calls, [], "після перезапуску тест не повторюється автоматично")
        await self.client.post(f"{self.base}/tests/{job['id']}/reconcile")
        self.assertEqual(self.pairs.ttl, 0)

    async def test_existing_history_antispam_and_same_account_are_refused(self):
        self.assertEqual((await self.create(1, 1)).status_code, 422)
        self.pairs.history = True
        job = await self.wait(self.base, (await self.create()).json()["id"])
        item = (await self.items(self.base, job["id"]))["1:2"]
        self.assertEqual((item["status"], item["reason"]), ("skipped", "existing_history"))
        async with self.sessions() as db:
            db.add(TelegramAccountAntispam(account_id=3, state="spam_block", source="spambot", checked_at=NOW, changed_at=NOW))
            await db.commit()
        self.assertEqual((await self.create(3, 2)).status_code, 409, "відправник з SpamBlock не бере участі")


class CoordinatorIntegrationTests(OperationsCase):
    async def test_coordinator_skips_account_with_running_operation(self):
        from account_operations import block_reason, operation_running
        async with self.sessions() as db:
            job = AccountOperationJob(module="profile", status="running", title="t", payload={}, summary={},
                                      created_at=NOW, updated_at=NOW)
            db.add(job)
            await db.flush()
            db.add(AccountOperationItem(job_id=job.id, position=0, key="1", account_id=1, status="running", data={},
                                        updated_at=NOW))
            await db.commit()
            busy = list(await db.scalars(select(TelegramAccount.id).where(operation_running(TelegramAccount.id))))
            self.assertEqual(busy, [1])
            self.assertEqual(await block_reason(db, 1), "account_busy")
            self.assertIsNone(await block_reason(db, 2))


if __name__ == "__main__":
    unittest.main()

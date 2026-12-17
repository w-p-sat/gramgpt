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
from sqlalchemy import select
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
from telegram_service import DialogSyncError, ParserAuthorMessage, message_author, read_parser_authors_page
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
    def __init__(self):
        self.histories, self.calls, self.admins, self.gate = {}, [], {}, None

    async def read_chat_admin_ids(self, phone, chat_id):
        return self.admins.get(chat_id)

    async def read_parser_authors_page(self, phone, chat_id, cursor, limit, *, before):
        self.calls.append((chat_id, cursor, limit))
        if self.gate is not None:
            await self.gate.wait()
        history = [row for row in self.histories[chat_id] if row.date < before]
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
        self.assertEqual((await self.items(self.base, no_name["id"]))[2]["reason"], "first_name_required")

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


class AuthorTests(OperationsCase):
    base = "/api/message-authors"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.sessions() as db:
            for chat_id, title in ((-1001, "Робота Варшава"), (-1002, "Праця Краків"), (-1003, "Чужий чат")):
                db.add(TelegramChat(telegram_chat_id=chat_id, title=title, username=None, chat_type="supergroup",
                                    observed_at=NOW))
            for chat_id in (-1001, -1002):
                db.add(TelegramAccountChat(account_id=1, telegram_chat_id=chat_id, active=True,
                                           rights={"can_read": True}, last_seen_at=NOW))
            await db.commit()
        start = NOW - timedelta(days=2)
        self.since, self.until = start, NOW
        self.authors.histories = {
            -1001: [author(-1001, 1, start - timedelta(hours=1), 7, username="early"),  # до періоду
                    author(-1001, 2, start, 7, username="anna"),  # межа початку входить
                    author(-1001, 3, start + timedelta(hours=1), 8, username=None),
                    author(-1001, 4, start + timedelta(hours=2), None, kind="service"),
                    author(-1001, 5, start + timedelta(hours=3), None, kind="anonymous"),
                    author(-1001, 6, start + timedelta(hours=4), None, kind="channel"),
                    author(-1001, 7, start + timedelta(hours=5), 9, kind="bot", username="helper_bot"),
                    author(-1001, 8, NOW + timedelta(minutes=5), 7, username="anna")],  # після кінця
            -1002: [author(-1002, 1, start + timedelta(hours=6), 7, username="anna"),
                    author(-1002, 2, start + timedelta(hours=7), 7, username="anna")],
        }
        self.authors.admins = {-1001: {8}, -1002: None}

    async def permit(self, chat_id, level):
        response = await self.client.put(f"{self.base}/sources/{chat_id}/permission", json={"level": level})
        self.assertEqual(response.status_code, 200, response.text)

    async def start(self, chats=(-1001, -1002), **extra):
        return await self.client.post(f"{self.base}/jobs", json={
            "account_id": 1, "chat_ids": list(chats), "since": self.since.replace(tzinfo=timezone.utc).isoformat(),
            "until": self.until.replace(tzinfo=timezone.utc).isoformat(), "timezone": "Europe/Warsaw", **extra})

    async def test_one_author_in_two_chats_gives_one_row_and_counters(self):
        await self.permit(-1001, "contacts")
        await self.permit(-1002, "contacts")
        response = await self.start()
        self.assertEqual(response.status_code, 201, response.text)
        job = await self.wait(self.base, response.json()["id"])
        self.assertEqual((job["status"], job["counts"]), ("completed", {"done": 2}))
        result = (await self.client.get(f"{self.base}/jobs/{job['id']}/authors")).json()
        rows = {row["username"]: row for row in result["rows"]}
        self.assertEqual((rows["anna"]["messages"], rows["anna"]["chats"], len(rows["anna"]["per_chat"])), (3, 2, 1 + 1))
        self.assertNotIn("early", rows, "повідомлення до періоду не враховуються")
        self.assertIn(None, rows, "автор без username лишається в статистиці")
        self.assertTrue(rows["helper_bot"]["bot"])
        self.assertIs(rows[None]["admin"], True)
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        self.assertEqual((summary["authors"], summary["messages"]), (3, 5))
        self.assertEqual({key: summary["skipped"][key] for key in ("service", "anonymous", "channel")},
                         {"service": 1, "anonymous": 1, "channel": 1})
        self.assertEqual({row["chat_id"]: row["admin_status"] for row in summary["chats"]},
                         {-1001: "known", -1002: "unknown"})
        no_bots = (await self.client.get(f"{self.base}/jobs/{job['id']}/authors", params={"bots": "exclude"})).json()
        self.assertNotIn("helper_bot", {row["username"] for row in no_bots["rows"]})
        unknown = (await self.client.get(f"{self.base}/jobs/{job['id']}/authors", params={"admins": "unknown"})).json()
        self.assertEqual([row["username"] for row in unknown["rows"]], ["anna"])
        exported = await self.client.get(f"{self.base}/jobs/{job['id']}/authors.csv")
        self.assertEqual(exported.status_code, 200)
        self.assertIn("anna,3,2", exported.text)
        self.assertNotIn("helper_bot", exported.text, "боти типово не вивантажуються")
        self.assertEqual((csv_cell("=HYPERLINK(1)"), csv_cell("+1"), csv_cell("anna")), ("'=HYPERLINK(1)", "'+1", "anna"))

    async def test_repeated_page_does_not_double_and_restart_resumes_from_cursor(self):
        await self.permit(-1002, "contacts")
        response = await self.start(chats=(-1002,))
        job = await self.wait(self.base, response.json()["id"])
        async with self.sessions() as db:
            item = await db.scalar(select(AccountOperationItem).where(AccountOperationItem.job_id == job["id"]))
            item.status, item.data = "pending", {**item.data, "cursor": 0}  # та сама сторінка ще раз
            row = await db.get(AccountOperationJob, job["id"])
            row.status = "running"
            await db.commit()
        self.runner.spawn(job["id"], "authors")
        await self.wait(self.base, job["id"])
        async with self.sessions() as db:
            records = list(await db.scalars(select(MessageAuthorRecord).where(MessageAuthorRecord.job_id == job["id"])))
        self.assertEqual(len(records), 2)
        rows = (await self.client.get(f"{self.base}/jobs/{job['id']}/authors")).json()["rows"]
        self.assertEqual(rows[0]["messages"], 2)

    async def test_access_permission_dates_and_stats_only(self):
        await self.permit(-1001, "stats")
        denied = await self.start(chats=(-1001, -1002))
        self.assertEqual(denied.status_code, 403, "дозвіл перевіряється на сервері для прямого API")
        self.assertIn("Праця Краків", denied.json()["detail"])
        await self.permit(-1003, "contacts")
        inaccessible = await self.start(chats=(-1003,))
        self.assertEqual(inaccessible.status_code, 403, "доступ перевіряється окремо від дозволу")
        reversed_dates = await self.client.post(f"{self.base}/jobs", json={
            "account_id": 1, "chat_ids": [-1001], "since": NOW.replace(tzinfo=timezone.utc).isoformat(),
            "until": (NOW - timedelta(days=1)).replace(tzinfo=timezone.utc).isoformat()})
        self.assertEqual(reversed_dates.status_code, 422)
        naive = await self.client.post(f"{self.base}/jobs", json={
            "account_id": 1, "chat_ids": [-1001], "since": "2026-12-01T00:00:00", "until": "2026-12-02T00:00:00"})
        self.assertEqual(naive.status_code, 422, "дата без часового поясу не приймається")
        response = await self.start(chats=(-1001,))
        job = await self.wait(self.base, response.json()["id"])
        result = (await self.client.get(f"{self.base}/jobs/{job['id']}/authors")).json()
        self.assertEqual((result["mode"], result["rows"]), ("stats", []))
        summary = (await self.client.get(f"{self.base}/jobs/{job['id']}/summary")).json()
        self.assertEqual((summary["mode"], summary["authors"]), ("stats", 3))
        self.assertEqual((await self.client.get(f"{self.base}/jobs/{job['id']}/authors.csv")).status_code, 403)

    async def test_pause_and_stop_keep_progress(self):
        await self.permit(-1001, "contacts")
        await self.permit(-1002, "contacts")
        self.authors.gate = asyncio.Event()
        response = await self.start()
        job_id = response.json()["id"]
        await asyncio.sleep(0.05)
        self.assertEqual((await self.client.post(f"{self.base}/jobs/{job_id}/pause")).status_code, 200)
        self.authors.gate.set()
        paused = await self.wait(self.base, job_id)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual((await self.client.post(f"{self.base}/jobs/{job_id}/resume")).status_code, 200)
        done = await self.wait(self.base, job_id)
        self.assertEqual(done["status"], "completed")
        self.assertEqual((await self.client.post(f"{self.base}/jobs/{job_id}/stop")).status_code, 409)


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

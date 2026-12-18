"""Модуль «Повідомлення»: тимчасова SQLite, підмінний Telegram, підмінний AI. Мережа заблокована."""
import asyncio
import os
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import messenger_models  # noqa: F401
import runtime_version
from automation_control import account_restricted
from database import Base
from messenger_ai import Assistant, detect_language
from messenger_api import CONTRACT, messenger_router
from messenger_models import MessengerDialog, MessengerMessage
from messenger_telegram import MessengerRejected
from messenger_sync import utc_now
from models import AutomationControl, CoordinatorRestriction, TelegramAccount
from telegram_service import DialogSyncError
from test_classification_queue_api import ASGITransport, AsyncClient

START = datetime(2026, 12, 18, 9, 0, 0)


class NoNetwork:
    def __init__(self, *args, **kwargs):
        raise AssertionError("Реальний клієнт Telegram у тестах заборонено")


def message(telegram_id, text="", *, out=False, minutes=0, **extra):
    return {"telegram_id": telegram_id, "date": START + timedelta(minutes=minutes or telegram_id), "edit_date": None,
            "out": out, "text": text, "reply_to_id": extra.get("reply_to_id"), "forward_from": extra.get("forward_from"),
            "media_kind": extra.get("media_kind"), "media": extra.get("media"), "links": extra.get("links"),
            "reactions": extra.get("reactions")}


class FakeTelegram:
    """Підмінний адаптер: діалоги й історія кожного акаунта в пам'яті, журнал викликів, керовані помилки."""

    def __init__(self):
        self.accounts = {}
        self.calls = []
        self.errors = {}
        self.queues = {}

    def add(self, phone, user_id, username=None):
        self.accounts[phone] = {"me": {"user_id": user_id, "username": username, "name": phone, "photo_id": None},
                                "dialogs": {}}

    def dialog(self, phone, peer_id, title, messages, **flags):
        self.accounts[phone]["dialogs"][peer_id] = {
            "peer_id": peer_id, "title": title, "first_name": title.split()[0], "last_name": None,
            "username": flags.get("username"), "phone": None, "is_bot": flags.get("is_bot", False),
            "peer_status": "recently", "photo_id": None, "unread_count": flags.get("unread", 0), "unread_mark": False,
            "read_inbox_max_id": 0, "read_outbox_max_id": flags.get("read_outbox", 0), "pinned": False,
            "archived": flags.get("archived", False), "muted": False, "messages": list(messages)}

    def fail(self, name, error, times=1):
        self.errors[name] = [error, times]

    def maybe_fail(self, name):
        entry = self.errors.get(name)
        if entry and entry[1] > 0:
            entry[1] -= 1
            raise entry[0]

    async def read_dialogs(self, phone, *, avatar_dir=None, known_photos=None, own_photo=None):
        self.calls.append(("dialogs", phone))
        self.maybe_fail("read_dialogs")
        account = self.accounts[phone]
        rows = []
        for data in account["dialogs"].values():
            row = {key: value for key, value in data.items() if key != "messages"}
            row["top"] = data["messages"][-1] if data["messages"] else None
            rows.append(row)
        return {"me": dict(account["me"], avatar_file=None), "dialogs": rows, "avatars": {}}

    async def read_history(self, phone, peer_id, *, min_id=0, max_id=0, limit=50):
        self.calls.append(("history", phone, peer_id, min_id, max_id))
        self.maybe_fail("read_history")
        rows = [row for row in self.accounts[phone]["dialogs"][peer_id]["messages"]
                if row["telegram_id"] > min_id and (not max_id or row["telegram_id"] < max_id)]
        return rows[-limit:]

    def append(self, phone, peer_id, text, out=False, **extra):
        messages = self.accounts[phone]["dialogs"][peer_id]["messages"]
        row = message((messages[-1]["telegram_id"] if messages else 0) + 1, text, out=out, **extra)
        messages.append(row)
        return row

    async def send_text(self, phone, peer_id, text, *, reply_to=None):
        self.calls.append(("send", phone, peer_id, text, reply_to))
        self.maybe_fail("send_text")
        return self.append(phone, peer_id, text, out=True, reply_to_id=reply_to)

    async def send_file(self, phone, peer_id, path, *, kind, caption="", file_name=None, reply_to=None):
        self.calls.append(("send_file", phone, peer_id, kind, caption, file_name, Path(path).read_bytes()))
        self.maybe_fail("send_file")
        return self.append(phone, peer_id, caption, out=True, media_kind=kind, media={"name": file_name, "size": 3})

    async def mark_read(self, phone, peer_id, max_id=0, *, clear_mark=False):
        """Як messages.readHistory: межа прочитання зростає, непрочитані перераховуються."""
        self.calls.append(("read", phone, peer_id, max_id))
        self.maybe_fail("mark_read")
        if clear_mark:
            self.calls.append(("flag", phone, peer_id, "unread", False))
        dialog = self.accounts[phone]["dialogs"][peer_id]
        dialog["read_inbox_max_id"] = max(dialog["read_inbox_max_id"], max_id)
        dialog["unread_count"] = len([row for row in dialog["messages"]
                                      if not row["out"] and row["telegram_id"] > dialog["read_inbox_max_id"]])
        dialog["unread_mark"] = dialog["unread_mark"] and not clear_mark

    async def set_dialog_flag(self, phone, peer_id, flag, value):
        self.calls.append(("flag", phone, peer_id, flag, value))
        self.maybe_fail("set_dialog_flag")

    async def listen(self, phone, on_event, on_ready):
        """Постійне з'єднання: події з черги тесту; None — втрата з'єднання, виняток — помилка Telegram."""
        self.calls.append(("listen", phone))
        self.maybe_fail("listen")
        queue = self.queues.setdefault(phone, asyncio.Queue())
        await on_ready()
        while True:
            item = await queue.get()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            await on_event(item)

    def push(self, phone, item):
        self.queues.setdefault(phone, asyncio.Queue()).put_nowait(item)

    async def download_media(self, phone, peer_id, message_id, destination, *, thumb=False):
        self.calls.append(("download", phone, peer_id, message_id, thumb))
        path = Path(destination + ".jpg")
        path.write_bytes(b"\xff\xd8fake")
        return str(path)


class FakeAI:
    def __init__(self):
        self.prompts = []

    async def __call__(self, settings, secret, system, prompt):
        self.prompts.append((settings["provider"], system, prompt))
        if "варіанти" in prompt:
            return '{"variants": ["Добрий день!", "Вітаю, дякую за повідомлення.", "Так, звісно."]}'
        if "JSON" in prompt and "summary" in prompt:
            return '{"summary": "Питання про вакансію", "questions": ["Який графік?"], "open_issues": ["Оплата"], ' \
                   '"next_step": "Надіслати умови"}'
        if prompt.startswith("Переклади"):
            return "Hello"
        return "Відредагований текст"


class MessengerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{(self.directory / 'messenger.db').as_posix()}")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(patch("telegram_service.TelegramClient", NoNetwork))
        self.fake, self.ai = FakeTelegram(), FakeAI()
        async with self.sessions() as db:
            for index in (1, 2):
                db.add(TelegramAccount(id=index, name=f"Акаунт {index}", phone=f"38000000000{index}",
                                       username=None, status="connected", enabled=True))
                self.fake.add(f"38000000000{index}", 7000 + index, f"own_{index}")
            db.add(TelegramAccount(id=3, name="Відключений", phone="380000000003", status="not_connected", enabled=True))
            await db.commit()
        self.fake.dialog("380000000001", 101, "Олена Коваль", [message(1, "Доброго дня"), message(2, "Є вакансії?")],
                         unread=2, username="olena_k")
        self.fake.dialog("380000000001", 102, "Ігор", [message(1, "Привіт"), message(2, "Добре, дякую", out=True)],
                         read_outbox=2)
        self.fake.dialog("380000000001", 103, "Бот", [message(1, "Меню")], is_bot=True, unread=1)
        self.fake.dialog("380000000002", 201, "Марта", [message(i, f"Повідомлення {i}") for i in range(1, 121)],
                         unread=3)
        self.fake.dialog("380000000002", 202, "Архівний", [message(1, "Старе")], archived=True)
        await self.build()

    async def build(self):
        app = FastAPI()
        self.router = messenger_router(self.sessions, adapter=self.fake, assistant=Assistant(self.ai),
                                       media_dir=self.directory / "media", pause=0, stagger=0)
        self.addAsyncCleanup(self.router.sync.stop_worker)
        app.include_router(self.router)
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture",
                                  headers={"X-Messenger-Contract": str(CONTRACT)})
        self.addAsyncCleanup(self.client.aclose)

    async def sync(self):
        response = await self.client.post("/api/messenger/sync")
        self.assertEqual(response.status_code, 202, response.text)
        await self.router.sync.wait()

    async def dialogs(self, **params):
        return (await self.client.get("/api/messenger/dialogs", params=params)).json()

    async def dialog_id(self, peer_id):
        async with self.sessions() as db:
            return await db.scalar(select(MessengerDialog.id).where(MessengerDialog.peer_id == peer_id))

    async def count_messages(self, dialog_id):
        async with self.sessions() as db:
            return await db.scalar(select(func.count()).select_from(MessengerMessage).where(
                MessengerMessage.dialog_id == dialog_id))


class Synchronization(MessengerCase):
    async def test_sync_all_accounts_counts_and_no_duplicates(self):
        info = (await self.client.get("/api/messenger/info")).json()
        self.assertEqual(info["contract"], CONTRACT)
        self.assertTrue(info["sync"]["auto"], "автоматичне отримання типово ввімкнене (вимога користувача)")
        self.assertEqual(info["sync"]["interval"], 600)
        self.assertEqual(info["receiver"], {"enabled": False, "online": 0, "total": 0}, "приймач ще не запущено")
        self.assertEqual(info["ai"]["provider"], "off", "AI типово не підключено")
        await self.sync()
        self.assertNotIn(("dialogs", "380000000003"), self.fake.calls, "відключений акаунт не використовується")
        info = (await self.client.get("/api/messenger/info")).json()
        # Непрочитані без архіву: 2 (Олена) + 1 (бот) + 3 (Марта); без відповіді — Олена й Марта (бот не рахується).
        self.assertEqual(info["totals"], {"accounts_connected": 2, "unread": 6, "unanswered": 2})
        accounts = {row["id"]: row for row in (await self.client.get("/api/messenger/accounts")).json()}
        self.assertEqual((accounts[1]["unread"], accounts[1]["unanswered"], accounts[1]["status"]), (3, 1, "connected"))
        self.assertEqual(accounts[3]["status"], "disconnected", "відключені акаунти видно з їхнім статусом")
        self.assertEqual(accounts[1]["username"], "own_1", "username акаунта оновлено з власної сесії")
        marta = await self.dialog_id(201)
        self.assertEqual(await self.count_messages(marta), 30, "перша сторінка історії")
        self.fake.append("380000000002", 201, "Нове вхідне")
        await self.sync()
        await self.sync()
        self.assertEqual(await self.count_messages(marta), 31, "повторна синхронізація не дублює повідомлень")
        rows = (await self.dialogs(account_id=2))["rows"]
        self.assertEqual([row["title"] for row in rows], ["Марта"], "архів окремо")
        self.assertEqual((rows[0]["preview"], rows[0]["reply_state"]), ("Нове вхідне", "unanswered"))

    async def test_flood_wait_becomes_account_restriction(self):
        self.fake.fail("read_dialogs", DialogSyncError("rate_limit", 300, scope="account"))
        await self.sync()
        async with self.sessions() as db:
            restricted = await db.scalar(select(account_restricted(1, utc_now())))
        self.assertTrue(restricted, "FloodWait став обмеженням координатора")
        accounts = {row["id"]: row for row in (await self.client.get("/api/messenger/accounts")).json()}
        self.assertEqual(accounts[1]["status"], "restricted")
        self.assertEqual(accounts[2]["status"], "connected", "інший акаунт синхронізовано")
        calls = len(self.fake.calls)
        await self.sync()
        self.assertNotIn(("dialogs", "380000000001"), self.fake.calls[calls:], "обмежений акаунт пропускається")

    async def test_older_history_and_first_message_date(self):
        await self.sync()
        marta = await self.dialog_id(201)
        page = (await self.client.get(f"/api/messenger/dialogs/{marta}/messages", params={"limit": 50})).json()
        self.assertEqual((len(page["rows"]), page["has_more"], page["history_complete"]), (30, False, False))
        calls = len(self.fake.calls)
        older = (await self.client.post(f"/api/messenger/dialogs/{marta}/older")).json()
        self.assertEqual((older["added"], older["history_complete"]), (50, False))
        older = (await self.client.post(f"/api/messenger/dialogs/{marta}/older")).json()
        self.assertEqual((older["added"], older["history_complete"]), (40, True))
        self.assertEqual(len([call for call in self.fake.calls[calls:] if call[0] == "history"]), 2)
        first = (await self.client.get(f"/api/messenger/dialogs/{marta}/messages", params={"limit": 50})).json()
        before = first["rows"][0]["id"]
        async with self.sessions() as db:
            sort_key = (await db.get(MessengerMessage, before)).sort_key
        earlier = (await self.client.get(f"/api/messenger/dialogs/{marta}/messages",
                                         params={"limit": 200, "before": sort_key})).json()
        self.assertEqual(len(earlier["rows"]), 70)
        self.assertEqual(earlier["rows"][0]["text"], "Повідомлення 1")
        jump = (await self.client.get(f"/api/messenger/dialogs/{marta}/messages",
                                      params={"after": earlier["rows"][10]["sort_key"]})).json()
        self.assertEqual((len(jump["rows"]), jump["has_more"], jump["rows"][0]["text"]), (110, True, "Повідомлення 11"))
        detail = (await self.client.get(f"/api/messenger/dialogs/{marta}")).json()
        self.assertTrue(detail["history_complete"])
        self.assertTrue(detail["first_message_at"].startswith("2026-12-18T09:01"))
        self.assertEqual((await self.client.post(f"/api/messenger/dialogs/{marta}/older")).json()["added"], 0)

    async def test_periodic_full_pass_waits_interval_and_respects_emergency_stop(self):
        sync = self.router.sync
        sync.worker_started = utc_now()
        self.assertFalse(await sync.tick(), "повна звірка — не одразу після запуску: акаунти звіряє приймач")
        self.assertEqual(self.fake.calls, [])
        sync.worker_started = utc_now() - timedelta(seconds=601)
        await self.client.put("/api/messenger/settings/sync", json={"auto": True, "interval": 30})
        async with self.sessions() as db:
            db.add(AutomationControl(id=1, enabled=False, emergency_stopped=True))
            await db.commit()
        self.assertFalse(await self.router.sync.tick(), "аварійна зупинка блокує автоматичний режим")
        async with self.sessions() as db:
            (await db.get(AutomationControl, 1)).emergency_stopped = False
            await db.commit()
        self.assertTrue(await self.router.sync.tick())
        await self.router.sync.wait()
        self.assertFalse(await self.router.sync.tick(), "інтервал між проходами дотримано")
        await self.client.put("/api/messenger/settings/sync", json={"auto": False, "interval": 30})
        sync.state["finished_at"] = utc_now() - timedelta(hours=1)
        self.assertFalse(await sync.tick(), "вимкнене отримання не запускає звірку")


async def until(check, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not await check():
            await asyncio.sleep(0.01)


class Receiving(MessengerCase):
    """Отримання без натискання «Оновити»: первинна звірка, живі події, перепідключення, обмеження Telegram."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.receiver = self.router.receiver
        self.enterContext(patch("messenger_receiver.FIRST_RETRY", 0.05))
        self.enterContext(patch("messenger_receiver.RESTRICTED_CHECK", 0.05))
        self.enterContext(patch("messenger_receiver.UNAUTHORIZED_RETRY", 0.05))

    async def online(self, *account_ids):
        await self.receiver.reconcile()
        await until(lambda: self.all_ready(account_ids))

    async def all_ready(self, account_ids):
        return all(self.receiver.status.get(i, {}).get("state") == "online" and self.receiver.ready.get(i)
                   and self.receiver.ready[i].is_set() for i in account_ids)

    async def dialog(self, peer_id):
        async with self.sessions() as db:
            return await db.scalar(select(MessengerDialog).where(MessengerDialog.peer_id == peer_id))

    async def test_initial_sync_and_live_messages_without_refresh(self):
        await self.online(1, 2)
        self.assertEqual(set(self.receiver.tasks), {1, 2}, "відключений акаунт без з'єднання")
        self.assertNotIn(("listen", "380000000003"), self.fake.calls)
        # Первинна звірка відбулася сама: діалоги й історія вже в базі.
        olena = await self.dialog(101)
        self.assertEqual((olena.unread_count, await self.count_messages(olena.id)), (2, 2))
        info = (await self.client.get("/api/messenger/info")).json()
        self.assertEqual(info["receiver"], {"enabled": True, "online": 2, "total": 2})
        revision, unread_before = info["revision"], info["totals"]["unread"]
        # Нове вхідне від нового співрозмовника: діалог, повідомлення й лічильник — без «Оновити».
        row = self.fake.append("380000000001", 101, "Тест від Олени")
        self.fake.accounts["380000000001"]["dialogs"][101]["unread_count"] = 3  # так само бачить і Telegram
        self.fake.dialog("380000000001", 104, "Новий Кандидат", [message(1, "Добрий день, я щодо вакансії", minutes=9999)], unread=1)
        new_row = self.fake.accounts["380000000001"]["dialogs"][104]["messages"][0]
        self.fake.push("380000000001", {"type": "message", "peer_id": 101, "message": row, "user": None})
        self.fake.push("380000000001", {"type": "message", "peer_id": 104, "message": new_row,
                                        "user": {"peer_id": 104, "title": "Новий Кандидат", "first_name": "Новий",
                                                 "last_name": None, "username": "new_c", "phone": None, "is_bot": False,
                                                 "peer_status": "online", "photo_id": None}})

        async def arrived():
            dialog = await self.dialog(104)
            return dialog is not None and (await self.dialog(101)).unread_count == 3
        await until(arrived)
        await asyncio.gather(*self.receiver.catch_up_tasks)
        fresh = await self.dialog(104)
        self.assertEqual((fresh.title, fresh.unread_count, fresh.last_preview),
                         ("Новий Кандидат", 1, "Добрий день, я щодо вакансії"))
        listed = (await self.client.get("/api/messenger/dialogs", params={"tab": "unread"})).json()
        self.assertEqual(listed["rows"][0]["title"], "Новий Кандидат")
        self.assertGreater((await self.client.get("/api/messenger/info")).json()["revision"], revision)
        totals = (await self.client.get("/api/messenger/info")).json()["totals"]
        self.assertEqual(totals["unread"], unread_before + 2, "лічильник непрочитаних оновився сам")
        # Відповідь, надіслана з телефона: вихідне повідомлення в історії, діалог «Відповідь надіслано».
        sent = self.fake.append("380000000001", 101, "Відповідь з телефона", out=True)
        self.fake.push("380000000001", {"type": "message", "peer_id": 101, "message": sent, "user": None})
        self.fake.push("380000000001", {"type": "read_inbox", "peer_id": 101, "max_id": sent["telegram_id"], "still_unread": 0})
        self.fake.push("380000000001", {"type": "read_outbox", "peer_id": 101, "max_id": sent["telegram_id"]})

        async def answered():
            dialog = await self.dialog(101)
            return dialog.last_out and dialog.unread_count == 0 and dialog.read_outbox_max_id == sent["telegram_id"]
        await until(answered)
        view = (await self.client.get(f"/api/messenger/dialogs/{olena.id}")).json()
        self.assertEqual((view["reply_state"], view["unread"]), ("answered", 0))
        history = (await self.client.get(f"/api/messenger/dialogs/{olena.id}/messages")).json()["rows"]
        self.assertEqual([row["text"] for row in history[-2:]], ["Тест від Олени", "Відповідь з телефона"])
        self.assertEqual(history[-1]["status"], "read", "прочитання вихідного синхронізоване")
        # Редагування оновлює наявний рядок; повторна звірка не створює дублікатів.
        self.fake.push("380000000001", {"type": "edit", "peer_id": 101, "message": {**row, "text": "Тест від Олени (змінено)"},
                                        "user": None})
        await until(lambda: self.text_of(olena.id, row["telegram_id"], "Тест від Олени (змінено)"))
        await self.sync()
        self.assertEqual(await self.count_messages(olena.id), 4)

    async def text_of(self, dialog_id, telegram_id, text):
        async with self.sessions() as db:
            return await db.scalar(select(MessengerMessage.text).where(
                MessengerMessage.dialog_id == dialog_id, MessengerMessage.telegram_id == telegram_id)) == text

    async def test_reconnects_after_connection_loss_and_fills_gap(self):
        await self.online(1)
        olena = await self.dialog(101)
        self.fake.push("380000000001", None)  # з'єднання втрачено
        await until(lambda: self.state(1, "retrying"))
        missed = self.fake.append("380000000001", 101, "Прийшло, поки не було з'єднання")
        await until(lambda: self.all_ready([1]))
        self.assertEqual(self.fake.calls.count(("listen", "380000000001")), 2, "з'єднання відновлено автоматично")
        await until(lambda: self.text_of(olena.id, missed["telegram_id"], "Прийшло, поки не було з'єднання"))

    async def state(self, account_id, value):
        return self.receiver.status.get(account_id, {}).get("state") == value

    async def test_flood_wait_and_invalid_session_are_respected(self):
        self.fake.fail("listen", DialogSyncError("rate_limit", 600, scope="account"))
        await self.receiver.reconcile()
        await until(lambda: self.state(1, "restricted") or self.state(2, "restricted"))
        restricted = 1 if await self.state(1, "restricted") else 2
        async with self.sessions() as db:
            self.assertTrue(await db.scalar(select(account_restricted(restricted, utc_now()))),
                            "FloodWait — обмеження координатора, його бачать усі модулі")
        attempts = self.fake.calls.count(("listen", f"38000000000{restricted}"))
        await asyncio.sleep(0.3)
        self.assertEqual(self.fake.calls.count(("listen", f"38000000000{restricted}")), attempts,
                         "під час паузи Telegram з'єднання не відкривається")
        accounts = {row["id"]: row for row in (await self.client.get("/api/messenger/accounts")).json()}
        self.assertEqual(accounts[restricted]["live"]["state"], "restricted")
        await self.receiver.stop()
        self.fake.fail("listen", DialogSyncError("unauthorized"))
        async with self.sessions() as db:
            await db.execute(CoordinatorRestriction.__table__.delete())
            await db.commit()
        await self.receiver.reconcile()
        await until(lambda: self.state(1, "unauthorized") or self.state(2, "unauthorized"))

    async def test_disabled_or_emergency_stop_closes_connections(self):
        await self.online(1, 2)
        await self.client.put("/api/messenger/settings/sync", json={"auto": False, "interval": 600})
        await self.receiver.reconcile()
        self.assertEqual((self.receiver.tasks, self.receiver.summary()["enabled"]), ({}, False))
        await self.client.put("/api/messenger/settings/sync", json={"auto": True, "interval": 600})
        async with self.sessions() as db:
            db.add(AutomationControl(id=1, enabled=False, emergency_stopped=True))
            await db.commit()
        await self.receiver.reconcile()
        self.assertEqual(self.receiver.tasks, {}, "аварійна зупинка закриває з'єднання")

    async def test_send_and_live_echo_store_one_message(self):
        await self.online(1)
        olena = await self.dialog(101)
        original = self.fake.send_text

        async def send_with_echo(phone, peer_id, text, *, reply_to=None):
            row = await original(phone, peer_id, text, reply_to=reply_to)
            self.fake.push(phone, {"type": "message", "peer_id": peer_id, "message": row, "user": None})
            await asyncio.sleep(0.05)
            return row
        self.fake.send_text = send_with_echo
        response = await self.client.post(f"/api/messenger/dialogs/{olena.id}/messages",
                                          json={"text": "Надіслано з GramGPT", "client_key": "echo-key-0001"})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["status"], "sent")
        await asyncio.sleep(0.1)
        async with self.sessions() as db:
            rows = list(await db.scalars(select(MessengerMessage).where(
                MessengerMessage.dialog_id == olena.id, MessengerMessage.text == "Надіслано з GramGPT")))
        self.assertEqual([(row.state, row.client_key) for row in rows], [("sent", "echo-key-0001")], "один рядок")


class Sending(MessengerCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.sync()
        self.olena = await self.dialog_id(101)

    async def send(self, text, key="client-key-0001", **extra):
        return await self.client.post(f"/api/messenger/dialogs/{self.olena}/messages",
                                      json={"text": text, "client_key": key, **extra})

    async def test_send_from_dialog_account_once(self):
        await self.client.put(f"/api/messenger/dialogs/{self.olena}/draft", json={"text": "Чернетка"})
        self.assertEqual([row["title"] for row in (await self.dialogs(tab="drafts"))["rows"]], ["Олена Коваль"])
        sent = await self.send("Так, є кілька вакансій", reply_to_id=2)
        self.assertEqual(sent.status_code, 201, sent.text)
        self.assertEqual((sent.json()["status"], sent.json()["telegram_id"]), ("sent", 3))
        self.assertEqual(self.fake.calls[-1], ("send", "380000000001", 101, "Так, є кілька вакансій", 2))
        again = await self.send("Так, є кілька вакансій")
        self.assertEqual(again.json()["id"], sent.json()["id"])
        self.assertEqual(len([call for call in self.fake.calls if call[0] == "send"]), 1, "повтор не надсилає вдруге")
        await self.sync()
        self.assertEqual(await self.count_messages(self.olena), 3, "синхронізація не дублює надіслане")
        row = (await self.dialogs())["rows"]
        olena = next(item for item in row if item["id"] == self.olena)
        self.assertEqual((olena["reply_state"], olena["has_draft"]), ("answered", False), "чернетку очищено")
        page = (await self.client.get(f"/api/messenger/dialogs/{self.olena}/messages")).json()
        self.assertEqual(page["rows"][-1]["reply_to"]["text"], "Є вакансії?")

    async def test_flood_wait_fails_honestly_and_blocks_until_restriction_ends(self):
        self.fake.fail("send_text", DialogSyncError("rate_limit", 120, scope="account"))
        failed = await self.send("Перше")
        self.assertEqual(failed.status_code, 429)
        detail = failed.json()["detail"]
        self.assertEqual((detail["code"], detail["message"]["status"]), ("rate_limit", "failed"),
                         "без фальшивого успіху")
        blocked = await self.client.post(f"/api/messenger/messages/{detail['message']['id']}/retry")
        self.assertEqual((blocked.status_code, blocked.json()["detail"]["code"]), (429, "account_restricted"))
        self.assertEqual(len([call for call in self.fake.calls if call[0] == "send"]), 1, "FloodWait не обходиться")
        async with self.sessions() as db:
            for row in await db.scalars(select(CoordinatorRestriction)):
                row.retry_at, row.recovered_at = utc_now() - timedelta(seconds=1), utc_now()
            await db.commit()
        retried = await self.client.post(f"/api/messenger/messages/{detail['message']['id']}/retry")
        self.assertEqual((retried.status_code, retried.json()["status"]), (200, "sent"))
        self.assertEqual(await self.count_messages(self.olena), 3)

    async def test_peer_flood_privacy_and_discard(self):
        self.fake.fail("send_text", MessengerRejected("privacy"))
        failed = await self.send("Текст", key="client-key-0002")
        self.assertEqual((failed.status_code, failed.json()["detail"]["code"]), (409, "privacy"))
        message_id = failed.json()["detail"]["message"]["id"]
        self.assertEqual((await self.client.delete(f"/api/messenger/messages/{message_id}")).status_code, 204)
        self.assertEqual(await self.count_messages(self.olena), 2)

    async def test_disconnected_account_never_reaches_telegram(self):
        async with self.sessions() as db:
            (await db.get(TelegramAccount, 1)).status = "not_connected"
            await db.commit()
        calls = len(self.fake.calls)
        refused = await self.send("Текст", key="client-key-0003")
        self.assertEqual((refused.status_code, refused.json()["detail"]["code"]), (409, "account_unavailable"))
        self.assertEqual(self.fake.calls[calls:], [])

    async def test_attachment_upload_and_cached_media(self):
        response = await self.client.post(
            f"/api/messenger/dialogs/{self.olena}/attachments",
            params={"kind": "document", "name": "умови.pdf", "client_key": "client-key-0004", "caption": "Умови"},
            content=b"pdf", headers={"Content-Type": "application/pdf"})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(self.fake.calls[-1][:6], ("send_file", "380000000001", 101, "document", "Умови", "умови.pdf"))
        self.assertEqual(self.fake.calls[-1][6], b"pdf")
        calls = len(self.fake.calls)
        media = await self.client.get(f"/api/messenger/media/{response.json()['id']}")
        self.assertEqual((media.status_code, media.content), (200, b"pdf"))
        self.assertEqual(self.fake.calls[calls:], [], "надісланий файл узято з кешу")
        files = (await self.client.get(f"/api/messenger/dialogs/{self.olena}/shared", params={"kind": "files"})).json()
        self.assertEqual(len(files["rows"]), 1)

    async def test_lazy_media_download_cached(self):
        self.fake.append("380000000001", 101, "", media_kind="photo", media={"width": 10, "height": 10})
        await self.sync()
        page = (await self.client.get(f"/api/messenger/dialogs/{self.olena}/messages")).json()
        photo = page["rows"][-1]
        self.assertEqual(photo["media_kind"], "photo")
        for _ in range(2):
            self.assertEqual((await self.client.get(photo["thumb"])).status_code, 200)
        self.assertEqual(len([call for call in self.fake.calls if call[0] == "download"]), 1, "кеш вкладень")
        media = (await self.client.get(f"/api/messenger/dialogs/{self.olena}/shared", params={"kind": "media"})).json()
        self.assertEqual(len(media["rows"]), 1)


class DialogActions(MessengerCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.sync()
        self.olena = await self.dialog_id(101)

    async def act(self, action):
        return await self.client.post(f"/api/messenger/dialogs/{self.olena}/actions", json={"action": action})

    async def test_telegram_actions_and_local_flags(self):
        self.assertEqual((await self.dialogs(tab="unread"))["total"], 3)
        counts = (await self.client.get("/api/messenger/dialogs/counts")).json()
        self.assertEqual(counts, {"all": 4, "unread": 3, "unanswered": 2, "important": 0, "archive": 1, "drafts": 0})
        self.assertEqual((await self.client.get("/api/messenger/dialogs/counts", params={"account_id": 2})).json()["all"], 1)
        read = (await self.act("read")).json()
        self.assertEqual((read["unread"], read["unread_mark"]), (0, False))
        self.assertIn(("read", "380000000001", 101, 2), self.fake.calls)
        self.assertEqual((await self.act("unread")).json()["unread_mark"], True)
        self.assertEqual((await self.act("pin")).json()["pinned"], True)
        self.assertEqual((await self.act("mute")).json()["muted"], True)
        calls = len(self.fake.calls)
        self.assertEqual((await self.act("important")).json()["important"], True)
        self.assertEqual(self.fake.calls[calls:], [], "«Важливі» — локальна позначка")
        self.assertEqual([row["id"] for row in (await self.dialogs(tab="important"))["rows"]], [self.olena])
        self.assertEqual((await self.dialogs())["rows"][0]["id"], self.olena, "закріплений угорі")
        archived = (await self.act("archive")).json()
        self.assertTrue(archived["archived"])
        self.assertIn(self.olena, [row["id"] for row in (await self.dialogs(tab="archive"))["rows"]])

    async def test_failed_action_changes_nothing(self):
        self.fake.fail("set_dialog_flag", MessengerRejected("network"))
        response = await self.act("pin")
        self.assertEqual((response.status_code, response.json()["detail"]["code"]), (502, "network"))
        detail = (await self.client.get(f"/api/messenger/dialogs/{self.olena}")).json()
        self.assertFalse(detail["pinned"], "без фальшивого успіху")

    async def test_search_account_filter_tags_and_notes(self):
        self.assertEqual([row["title"] for row in (await self.dialogs(search="@olena"))["rows"]], ["Олена Коваль"])
        self.assertEqual((await self.dialogs(search="вакансії"))["total"], 1, "пошук за останнім повідомленням")
        self.assertEqual((await self.dialogs(search="немає такого"))["total"], 0)
        self.assertEqual({row["account_id"] for row in (await self.dialogs(account_id=1))["rows"]}, {1})
        tag = (await self.client.post("/api/messenger/tags", json={"name": "Новий кандидат", "color": "#F8C35B"})).json()
        self.assertEqual(tag["color"], "#f8c35b")
        duplicate = await self.client.post("/api/messenger/tags", json={"name": "новий кандидат"})
        self.assertEqual(duplicate.status_code, 409)
        tagged = (await self.client.put(f"/api/messenger/dialogs/{self.olena}/tags", json={"tag_ids": [tag["id"]]})).json()
        self.assertEqual(tagged["tags"], [tag["id"]])
        self.assertEqual([row["id"] for row in (await self.dialogs(tag_id=tag["id"]))["rows"]], [self.olena])
        note = (await self.client.post(f"/api/messenger/dialogs/{self.olena}/notes", json={"text": "Цікавиться складом"})).json()
        edited = (await self.client.patch(f"/api/messenger/notes/{note['id']}", json={"text": "Цікавиться складом у Львові"})).json()
        self.assertEqual(edited["text"], "Цікавиться складом у Львові")
        self.assertEqual(len((await self.client.get(f"/api/messenger/dialogs/{self.olena}/notes")).json()), 1)
        self.assertEqual((await self.client.delete(f"/api/messenger/notes/{note['id']}")).status_code, 204)
        self.assertEqual((await self.client.delete(f"/api/messenger/tags/{tag['id']}")).status_code, 204)
        self.assertEqual((await self.client.get(f"/api/messenger/dialogs/{self.olena}")).json()["tags"], [])
        self.assertFalse([call for call in self.fake.calls if call[0] in ("send", "flag", "read")],
                         "нотатки й теги не надсилаються в Telegram")


class TemplatesSettingsAI(MessengerCase):
    async def test_templates_crud(self):
        category = (await self.client.post("/api/messenger/template-categories", json={"name": "Вітання"})).json()
        template = (await self.client.post("/api/messenger/templates", json={
            "title": "Привітання", "text": "Вітаю, {{first_name}}! Пише {{account}}.", "category_id": category["id"]})).json()
        copy = (await self.client.post(f"/api/messenger/templates/{template['id']}/duplicate")).json()
        self.assertEqual(copy["title"], "Привітання (копія)")
        favorite = (await self.client.patch(f"/api/messenger/templates/{copy['id']}", json={"favorite": True})).json()
        self.assertTrue(favorite["favorite"])
        listing = (await self.client.get("/api/messenger/templates")).json()
        self.assertEqual([row["id"] for row in listing["templates"]], [copy["id"], template["id"]], "обрані першими")
        self.assertIn("first_name", listing["variables"])
        await self.client.delete(f"/api/messenger/template-categories/{category['id']}")
        listing = (await self.client.get("/api/messenger/templates")).json()
        self.assertEqual({row["category_id"] for row in listing["templates"]}, {None}, "шаблони лишаються без категорії")
        self.assertEqual((await self.client.delete(f"/api/messenger/templates/{copy['id']}")).status_code, 204)

    async def test_settings_and_secret_key_never_returned(self):
        general = await self.client.put("/api/messenger/settings/general", json={
            "font_size": 15, "density": "compact", "avatars": False, "enter_sends": False, "save_drafts": True,
            "mark_read_on_open": False})
        self.assertEqual(general.status_code, 200)
        saved = await self.client.put("/api/messenger/settings/ai", json={
            "provider": "openai", "base_url": "http://127.0.0.1:11434/v1", "model": "llama3", "language": "uk",
            "instructions": "Коротко", "api_key": "secret-value-123"})
        body = saved.json()
        self.assertTrue(body["ai"]["api_key_set"])
        self.assertNotIn("secret-value-123", saved.text)
        self.assertNotIn("secret-value-123", (await self.client.get("/api/messenger/settings")).text)
        await self.build()  # «перезапуск»: нова інстанція з тією самою базою
        settings = (await self.client.get("/api/messenger/settings")).json()
        self.assertEqual((settings["general"]["density"], settings["ai"]["model"]), ("compact", "llama3"))
        cleared = (await self.client.put("/api/messenger/settings/ai", json={
            "provider": "off", "clear_key": True})).json()
        self.assertFalse(cleared["ai"]["api_key_set"])

    async def test_ai_off_then_suggestions_never_send(self):
        await self.sync()
        olena = await self.dialog_id(101)
        off = await self.client.post("/api/messenger/ai/replies", json={"dialog_id": olena})
        self.assertEqual((off.status_code, off.json()["detail"]["code"]), (503, "ai_off"))
        self.assertEqual(self.ai.prompts, [], "вимкнений AI не викликається")
        await self.client.put("/api/messenger/settings/ai", json={"provider": "openai", "base_url": "http://127.0.0.1:1/v1",
                                                                  "model": "m", "language": "uk"})
        replies = (await self.client.post("/api/messenger/ai/replies", json={"dialog_id": olena})).json()
        self.assertEqual(len(replies["variants"]), 3)
        self.assertIn("Олена Коваль: Є вакансії?", self.ai.prompts[-1][2], "контекст поточної переписки")
        shorter = (await self.client.post("/api/messenger/ai/replies", json={
            "dialog_id": olena, "variant": replies["variants"][1], "adjust": "shorter"})).json()
        self.assertEqual(len(shorter["variants"]), 1)
        edited = (await self.client.post("/api/messenger/ai/edit", json={"text": "привіт", "mode": "professional"})).json()
        self.assertEqual(edited["text"], "Відредагований текст")
        custom = await self.client.post("/api/messenger/ai/edit", json={"text": "привіт", "mode": "custom"})
        self.assertEqual(custom.json()["detail"]["code"], "instruction_missing")
        translated = (await self.client.post("/api/messenger/ai/translate", json={"text": "Привіт, як справи?",
                                                                                  "target": "en"})).json()
        self.assertEqual(translated, {"text": "Hello", "detected": "uk"})
        analysis = (await self.client.post("/api/messenger/ai/analyze", json={"dialog_id": olena})).json()
        self.assertEqual(analysis["next_step"], "Надіслати умови")
        self.assertEqual((await self.client.post("/api/messenger/ai/test")).json()["ok"], True)
        self.assertFalse([call for call in self.fake.calls if call[0] in ("send", "send_file")], "AI нічого не надсилає")

    def test_language_detection(self):
        for text, expected in (("Привіт, як справи?", "uk"), ("Привет, что нового?", "ru"), ("Hello there", "en"),
                               ("Dzień dobry, proszę", "pl"), ("Schöne Grüße", "de"), ("12345", None)):
            self.assertEqual(detect_language(text), expected, text)


class ContractAndRuntime(MessengerCase):
    async def test_mutations_require_same_contract(self):
        await self.sync()
        olena = await self.dialog_id(101)
        for headers in ({"X-Messenger-Contract": "0"}, {"X-Messenger-Contract": ""}):
            refused = await self.client.post(f"/api/messenger/dialogs/{olena}/messages", headers=headers,
                                             json={"text": "x", "client_key": "client-key-0005"})
            self.assertEqual((refused.status_code, refused.json()["detail"]["code"]), (409, "contract_mismatch"))
        self.assertFalse([call for call in self.fake.calls if call[0] == "send"])
        self.assertEqual((await self.client.get("/api/messenger/info", headers={"X-Messenger-Contract": "0"})).status_code,
                         200, "читання доступне, щоб інтерфейс показав попередження")

    def test_runtime_detects_changed_backend_code(self):
        with TemporaryDirectory() as directory:
            backend = Path(directory)
            (backend / "main.py").write_text("x", encoding="utf-8")
            (backend / "test_x.py").write_text("x", encoding="utf-8")
            started = time.time() - 100
            self.assertEqual(runtime_version.changed_sources(backend, started), ["main.py"], "тести не враховуються")
            os.utime(backend / "main.py", (started - 50, started - 50))
            self.assertEqual(runtime_version.changed_sources(backend, started), [])
            git = backend / ".git"
            (git / "refs" / "heads").mkdir(parents=True)
            (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (git / "refs" / "heads" / "main").write_text("abc123\n", encoding="utf-8")
            self.assertEqual(runtime_version.git_head(backend), "abc123")



class ReadState(MessengerCase):
    """Двостороння синхронізація прочитання: GramGPT → Telegram і Telegram → GramGPT, без повернення «непрочитано»."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.sync()
        self.olena = await self.dialog_id(101)
        self.telegram = self.fake.accounts["380000000001"]["dialogs"][101]

    async def read(self, dialog_id=None, max_id=None):
        body = {"action": "read"} | ({"max_id": max_id} if max_id is not None else {})
        return await self.client.post(f"/api/messenger/dialogs/{dialog_id or self.olena}/actions", json=body)

    async def view(self):
        return (await self.client.get(f"/api/messenger/dialogs/{self.olena}")).json()

    async def state(self):
        info = (await self.client.get("/api/messenger/info")).json()
        counts = (await self.client.get("/api/messenger/dialogs/counts")).json()
        accounts = {row["id"]: row["unread"] for row in (await self.client.get("/api/messenger/accounts")).json()}
        unread_tab = [row["id"] for row in (await self.dialogs(tab="unread"))["rows"]]
        return info["totals"], counts, accounts, unread_tab

    async def test_reading_marks_telegram_and_every_counter_independent_of_unanswered(self):
        totals, counts, accounts, unread_tab = await self.state()
        self.assertEqual((totals["unread"], counts["unread"], accounts[1]), (6, 3, 3))
        self.assertIn(self.olena, unread_tab)
        unanswered = totals["unanswered"]
        response = await self.read(max_id=2)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["unread"], response.json()["unread_mark"]), (0, False))
        self.assertIn(("read", "380000000001", 101, 2), self.fake.calls, "readHistory у Telegram до показаного")
        self.assertEqual((self.telegram["read_inbox_max_id"], self.telegram["unread_count"]), (2, 0))
        totals, counts, accounts, unread_tab = await self.state()
        self.assertEqual((totals["unread"], counts["unread"], accounts[1]), (4, 2, 1), "лічильники перераховано")
        self.assertNotIn(self.olena, unread_tab, "прочитаний діалог зник із «Непрочитаних»")
        self.assertEqual(totals["unanswered"], unanswered, "«Без відповіді» не залежить від прочитання")
        self.assertEqual((await self.view())["reply_state"], "unanswered")
        calls = len(self.fake.calls)
        self.assertEqual((await self.read(max_id=2)).status_code, 200)
        self.assertEqual(self.fake.calls[calls:], [], "уже прочитаний діалог не смикає Telegram повторно")

    async def test_only_shown_messages_are_read(self):
        response = await self.read(max_id=1)
        self.assertEqual(response.json()["unread"], 1, "повідомлення 2 не показане — лишається непрочитаним")
        self.assertIn(self.olena, [row["id"] for row in (await self.dialogs(tab="unread"))["rows"]])

    async def test_stale_sync_snapshot_and_restart_do_not_resurrect_unread(self):
        await self.read(max_id=2)
        # Знімок Telegram, отриманий до прочитання (звірка запущена раніше), не повертає «непрочитано».
        self.telegram.update(read_inbox_max_id=0, unread_count=2)
        await self.sync()
        self.assertEqual((await self.view())["unread"], 0)
        self.telegram.update(read_inbox_max_id=2, unread_count=0)
        await self.build()  # перезапуск застосунку: та сама база
        await self.sync()
        view = await self.view()
        self.assertEqual((view["unread"], view["unread_mark"]), (0, False))
        # Нове вхідне після прочитаного — знову непрочитане (межа прочитання не «з'їдає» нові).
        self.fake.append("380000000001", 101, "Ще питання")
        self.telegram["unread_count"] = 1
        await self.sync()
        self.assertEqual((await self.view())["unread"], 1)

    async def test_manual_unread_mark_is_cleared_in_telegram_on_read(self):
        await self.read(max_id=2)
        flagged = await self.client.post(f"/api/messenger/dialogs/{self.olena}/actions", json={"action": "unread"})
        self.assertTrue(flagged.json()["unread_mark"])
        self.telegram["unread_mark"] = True
        self.assertIn(self.olena, [row["id"] for row in (await self.dialogs(tab="unread"))["rows"]])
        response = await self.read(max_id=2)
        self.assertFalse(response.json()["unread_mark"])
        self.assertIn(("flag", "380000000001", 101, "unread", False), self.fake.calls, "позначку знято й у Telegram")
        await self.sync()
        self.assertFalse((await self.view())["unread_mark"])

    async def test_telegram_error_is_reported_and_state_kept_for_retry(self):
        self.fake.fail("mark_read", DialogSyncError("network"))
        failed = await self.read(max_id=2)
        self.assertGreaterEqual(failed.status_code, 400)
        self.assertIn("detail", failed.json())
        self.assertEqual((await self.view())["unread"], 2, "без підтвердження Telegram — не прочитано")
        self.assertEqual((await self.read(max_id=2)).json()["unread"], 0, "повторна спроба вдається")
        self.fake.fail("mark_read", DialogSyncError("rate_limit", 300, scope="account"))
        self.fake.append("380000000001", 101, "Нове")
        await self.sync()
        limited = await self.read(max_id=3)
        self.assertEqual(limited.status_code, 429, limited.text)
        async with self.sessions() as db:
            self.assertTrue(await db.scalar(select(account_restricted(1, utc_now()))), "FloodWait поважається")

    async def test_read_in_telegram_and_late_events_through_receiver(self):
        receiver = self.router.receiver
        handle = receiver.handle
        # Прочитано в Telegram (телефон / Telegram Desktop).
        await handle(1, {"type": "read_inbox", "peer_id": 101, "max_id": 2, "still_unread": 0})
        self.assertEqual((await self.view())["unread"], 0)
        # Запізніла подія з меншою межею не повертає «непрочитано».
        await handle(1, {"type": "read_inbox", "peer_id": 101, "max_id": 1, "still_unread": 1})
        self.assertEqual((await self.view())["unread"], 0)
        # Уже прочитане повідомлення, що прийшло подією повторно (звірка/перепідключення), не рахується.
        old = dict(self.telegram["messages"][1], text="Є вакансії? (дубль)")
        await handle(1, {"type": "message", "peer_id": 101, "message": old, "user": None})
        self.assertEqual((await self.view())["unread"], 0)
        fresh = self.fake.append("380000000001", 101, "Нове вхідне")
        await handle(1, {"type": "message", "peer_id": 101, "message": fresh, "user": None})
        self.assertEqual((await self.view())["unread"], 1, "нове вхідне — непрочитане")
        await self.read(max_id=fresh["telegram_id"])
        self.assertEqual((await self.view())["unread"], 0, "показане в активному діалозі — прочитане")


if __name__ == "__main__":
    unittest.main()

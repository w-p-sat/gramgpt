"""Праймінг: пакетні завдання, розклад, підтвердження власності, керування й звіти.

Тимчасова SQLite, підмінний клієнт Telegram (реальний ``TelegramClient`` падає під час створення), підмінний бот
перевірки й керований годинник: віртуальний час іде в SCALE разів швидше, тож години розкладу минають за секунди.
"""
import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import account_operations
import priming
import priming_verify
from account_operations import OperationRunner, recover_operations
from account_operations_models import AccountOperationItem, AccountOperationJob, PrimingRecipient
from database import Base
from models import CoordinatorTask, TelegramAccount, TelegramAccountFolder, TelegramAccountFolderMember
from priming_batch import priming_batch_router
from priming_schedule import Window, build_plan, hms_seconds, human_duration, normalize_username, parse_recipients
from telegram_account_ops import OwnProfile, PeerUnavailable
from telegram_service import DialogSyncError
from test_classification_queue_api import ASGITransport, AsyncClient

START = datetime(2026, 12, 21, 8, 0)  # понеділок, 10:00 за Києвом (UTC+2)
SCALE = 2000


class NoNetwork:
    def __init__(self, *args, **kwargs):
        raise AssertionError("Реальний клієнт Telegram у тестах заборонено")


class ScaledClock:
    """Керований годинник: віртуальний час = START + реальний час × SCALE + ручні стрибки."""

    def __init__(self, start=START, scale=SCALE):
        self.start, self.scale, self.offset = start, scale, 0.0
        self.origin = time.monotonic()

    def now(self):
        return self.start + timedelta(seconds=(time.monotonic() - self.origin) * self.scale + self.offset)

    async def sleep(self, seconds):
        await asyncio.sleep(max(0.0, seconds) / self.scale)

    def jump(self, seconds):
        self.offset += seconds


class FakeTimers:
    """Підмінний Telegram: стан таймера на пару, власники username, службові події на боці отримувача."""
    PeerUnavailable = PeerUnavailable

    def __init__(self):
        self.uids, self.usernames, self.owners, self.phone_of = {}, {}, {}, {}
        self.ttl, self.history, self.events = {}, set(), {}
        self.calls, self.fail_restore, self.unauthorized, self.flood, self.peer_flood = [], set(), set(), set(), set()
        self.deliver, self.next_id = True, 100

    def account(self, phone, uid, username):
        self.uids[phone], self.usernames[phone] = uid, username
        self.owners[username], self.phone_of[uid] = uid, phone

    def ttl_supported(self):
        return True

    async def read_own_profile(self, phone):
        self.calls.append(("profile", phone))
        return OwnProfile(self.uids[phone], "Name", "", "", self.usernames.get(phone), False, None)

    async def read_sender_state(self, phone, username, uid):
        self.calls.append(("read", phone, username))
        if phone in self.unauthorized:
            raise DialogSyncError("unauthorized")
        if username in getattr(self, "missing", ()):
            raise PeerUnavailable("peer_not_found")
        if self.owners.get(username) != uid:
            raise PeerUnavailable("peer_mismatch")
        return {"has_history": (phone, uid) in self.history, "last_message_id": None,
                "ttl": self.ttl.get((phone, uid), 0), "ttl_known": True}

    async def set_pair_ttl(self, phone, username, uid, period):
        self.calls.append(("set", phone, username, period))
        if phone in self.flood:
            raise DialogSyncError("rate_limit", 600, scope="account")
        if phone in self.peer_flood:
            raise PeerUnavailable("peer_flood")
        if period == 0 and phone in self.fail_restore:
            raise RuntimeError("network")
        self.ttl[(phone, uid)] = period
        self.next_id += 1
        recipient = self.phone_of.get(uid)
        if recipient and self.deliver:
            self.events.setdefault((recipient, self.uids[phone]), []).append(
                {"id": self.next_id, "at": START.isoformat(), "period": period, "out": False})
        return {"accepted": True, "message_id": self.next_id}

    async def observe_pair(self, phone, peer_uid, *, min_id=0, dialogs_limit=100):
        self.calls.append(("observe", phone))
        events = self.events.get((phone, peer_uid), [])
        return {"dialog_count": 1, "present": bool(events), "top_message_id": None,
                "events": [row for row in events if row["id"] > min_id]}

    def telegram_calls(self):
        return [call for call in self.calls]


class FakeBot:
    def __init__(self, configured=True):
        self.configured, self.rows = configured, []

    def config(self):
        return {"token": "x", "username": "verify_bot"} if self.configured else None

    async def updates(self, offset):
        if not self.configured:
            raise priming_verify.BotUnavailable("not_configured")
        return [row for row in self.rows if row["update_id"] >= offset]


def config(**values):
    base = {"name": "Праймінг №1", "sender_ids": [1, 2, 3], "recipients_text": "@alpha_one\n@bravo_two\n@charlie_3",
            "start_gap": {"hours": 0, "minutes": 0, "seconds": 30}, "action_gap": {"hours": 0, "minutes": 5,
                                                                                   "seconds": 0},
            "timezone": "Europe/Kyiv", "all_day": True, "work_start": "09:00", "work_end": "18:00",
            "days": [0, 1, 2, 3, 4, 5, 6], "concurrency": 2, "mode": "simulation"}
    return {**base, **values}


def names(count, prefix="user"):
    return "\n".join(f"@{prefix}_{index:03d}" for index in range(count))


class PrimingCase(unittest.IsolatedAsyncioTestCase):
    accounts = 20
    simulation = True

    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{(self.directory / 'priming.db').as_posix()}")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(patch.object(priming, "OBSERVE_DELAY", 0))
        self.enterContext(patch("telegram_service.TelegramClient", NoNetwork))
        self.enterContext(patch("telegram_account_ops.telegram_service.TelegramClient", NoNetwork))
        self.clock = ScaledClock()
        self.fake, self.bot = FakeTimers(), FakeBot()
        await self.build_app()
        async with self.sessions() as db:
            folder = TelegramAccountFolder(id=1, name="Робочі", created_at=START)
            db.add(folder)
            for index in range(1, self.accounts + 1):
                phone = f"38000000{index:04}"
                db.add(TelegramAccount(id=index, name=f"Акаунт №{index:02}", phone=phone, username=f"own_{index:03d}",
                                       status="connected", enabled=True))
                self.fake.account(phone, 5000 + index, f"own_{index:03d}")
            await db.flush()
            for index in range(1, 6):
                db.add(TelegramAccountFolderMember(account_id=index, folder_id=1))
            await db.commit()

    async def build_app(self):
        self.runner = OperationRunner(self.sessions)
        self.addAsyncCleanup(self.runner.close)

        async def get_db():
            async with self.sessions() as db:
                yield db

        app = FastAPI()
        # Симуляція (без Telegram) дозволена лише тут — в автоматичних тестах.
        self.router = priming_batch_router(get_db, self.runner, adapter=self.fake, bot=self.bot, clock=self.clock,
                                           allow_simulation=self.simulation)
        app.include_router(self.router)
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(self.client.aclose)

    async def restart(self):
        """Імітація перезапуску: виконавці зупиняються, стан відновлюється з SQLite новим процесом."""
        await self.runner.close()
        await recover_operations(self.sessions)
        await self.build_app()

    async def start(self, key=None, **values):
        body = {"config": config(**values)}
        if key:
            body["request_key"] = key
        return await self.client.post("/api/priming/tasks", json=body)

    async def task(self, task_id):
        return (await self.client.get(f"/api/priming/tasks/{task_id}")).json()

    async def wait(self, task_id, statuses=("completed", "partially_completed", "cancelled", "failed",
                                            "recovery_required"), check=None, limit=40.0):
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            view = await self.task(task_id)
            if (view["status"] in statuses and not view["active"]) if check is None else check(view):
                return view
            await asyncio.sleep(0.02)
        self.fail(f"Завдання не досягло стану: {view['status']} {view['counts']}")

    async def results(self, task_id, **params):
        return (await self.client.get("/api/priming/results", params={"task_id": task_id, "limit": 200,
                                                                      **params})).json()

    async def verify(self, *usernames, account=False):
        """Підтверджені отримувачі (для перевірки власних акаунтів) — записи з Telegram ID."""
        async with self.sessions() as db:
            for index, username in enumerate(usernames):
                uid = 9000 + index
                self.fake.owners[username] = uid
                db.add(PrimingRecipient(telegram_user_id=uid, username=username, method="bot",
                                        verified_at=START))
            await db.commit()

    async def items(self, task_id):
        async with self.sessions() as db:
            return list(await db.scalars(select(AccountOperationItem).where(AccountOperationItem.job_id == task_id)))


class RecipientParsing(PrimingCase):
    async def test_04_username_normalization(self):
        for line, expected in (("@Alpha_One", "alpha_one"), ("alpha_one", "alpha_one"),
                               ("https://t.me/Alpha_One", "alpha_one"), ("t.me/alpha_one/", "alpha_one"),
                               ("  @alpha_one  ", "alpha_one"), ("http://telegram.me/alpha_one?x=1", "alpha_one")):
            self.assertEqual(normalize_username(line), (expected, None), line)

    async def test_05_duplicates_case_insensitive(self):
        parsed = parse_recipients("@Alpha_One\nalpha_one\nhttps://t.me/ALPHA_ONE\n@bravo_two\n\n")
        self.assertEqual((parsed["total"], parsed["unique"], parsed["duplicates"]), (4, 2, 2))
        self.assertEqual(parsed["usernames"], ["alpha_one", "bravo_two"])

    async def test_06_invalid_lines_are_kept_for_correction(self):
        parsed = parse_recipients("@ab\n@1start\nhttps://t.me/+invite\nexample.com/x\n@ok_name\n@bad__name\n@end_")
        self.assertEqual(parsed["invalid"], 6)
        self.assertEqual([item["error"] for item in parsed["items"]],
                         ["invalid", "invalid", "invite", "unsupported", None, "invalid", "invalid"])
        self.assertEqual(parsed["items"][0]["line"], "@ab", "некоректний рядок не відкидається мовчки")

    async def test_07_txt_import_utf8_bom_crlf(self):
        text = ("\ufeff@alpha_one\r\nt.me/bravo_two\r\n\r\nне_юзернейм\r\n").encode("utf-8").decode("utf-8")
        response = await self.client.post("/api/priming/batch/recipients/parse", json={"text": text})
        data = response.json()
        self.assertEqual((data["total"], data["unique"], data["invalid"]), (3, 2, 1))
        self.assertEqual(data["usernames"], ["alpha_one", "bravo_two"])
        self.assertTrue(data["items"][2]["error_text"])

    async def test_08_maximum_100_recipients(self):
        response = await self.client.post("/api/priming/plan", json=config(recipients_text=names(101)))
        self.assertIn("over_limit", [error["code"] for error in response.json()["errors"]])
        refused = await self.start(recipients_text=names(101))
        self.assertEqual(refused.status_code, 422)
        accepted = await self.client.post("/api/priming/plan", json=config(recipients_text=names(100)))
        self.assertEqual(accepted.json()["errors"], [])

    async def test_09_empty_recipient_input(self):
        response = await self.client.post("/api/priming/plan", json=config(recipients_text="\n \n"))
        self.assertIn("no_recipients", [error["code"] for error in response.json()["errors"]])
        self.assertIsNone(response.json()["preview"])


class SenderSelection(PrimingCase):
    async def test_01_multiple_senders(self):
        created = await self.start(sender_ids=[1, 2, 3, 4], recipients_text=names(8))
        self.assertEqual(created.status_code, 201, created.text)
        view = await self.wait(created.json()["id"])
        self.assertEqual([row["account_id"] for row in view["accounts"]], [1, 2, 3, 4])
        self.assertEqual({row["assigned"] for row in view["accounts"]}, {2})

    async def test_02_select_by_folder(self):
        response = await self.client.post("/api/priming/batch/accounts/select",
                                          json={"mode": "folder", "folder_id": 1})
        self.assertEqual(response.json()["ids"], [1, 2, 3, 4, 5])

    async def test_03_select_first_n_exactly(self):
        async with self.sessions() as db:
            (await db.get(TelegramAccount, 2)).status = "disconnected"
            await db.commit()
        response = await self.client.post("/api/priming/batch/accounts/select", json={"mode": "first", "count": 10})
        self.assertEqual(response.json()["ids"], [1, 3, 4, 5, 6, 7, 8, 9, 10, 11], "рівно 10 доступних")
        too_many = await self.client.post("/api/priming/batch/accounts/select", json={"mode": "first", "count": 20})
        self.assertEqual(too_many.status_code, 422, "недоступні акаунти не підставляються мовчки")
        accounts = (await self.client.get("/api/priming/batch/accounts")).json()
        self.assertEqual(accounts[0]["folder"], "Робочі")
        self.assertFalse(accounts[1]["eligible"])


class Scheduling(PrimingCase):
    def window(self, **values):
        return Window.from_config({"timezone": "Europe/Kyiv", "all_day": True, **values})

    async def test_10_independent_intervals(self):
        plan = build_plan([1, 2, 3], [f"u{index}" for index in range(9)], start=START, start_gap=30,
                          action_gap=300, window=self.window(), concurrency=10, action_seconds=2)
        by_sender = {}
        for row in plan["actions"]:
            by_sender.setdefault(row["sender"], []).append(row["at"])
        self.assertEqual([times[0] for times in by_sender.values()],
                         [START, START + timedelta(seconds=30), START + timedelta(seconds=60)])
        for times in by_sender.values():
            self.assertEqual({(b - a).total_seconds() for a, b in zip(times, times[1:])}, {300.0})
        changed = build_plan([1, 2, 3], [f"u{index}" for index in range(9)], start=START, start_gap=90,
                             action_gap=300, window=self.window(), concurrency=10, action_seconds=2)
        firsts = sorted({row["at"] for row in changed["actions"] if row["index"] == 0})
        self.assertEqual(firsts[1] - firsts[0], timedelta(seconds=90))
        gaps = [row["at"] for row in changed["actions"] if row["sender"] == 1]
        self.assertEqual(gaps[1] - gaps[0], timedelta(seconds=300), "друга пауза не змінилася")
        self.assertEqual(len({row["recipient"] for row in plan["actions"]}), 9, "кожен отримувач один раз")

    async def test_11_hours_minutes_seconds(self):
        self.assertEqual(hms_seconds({"hours": 1, "minutes": 2, "seconds": 3}), 3723)
        self.assertEqual(human_duration(3723), "1 год 2 хв 3 с")
        for bad in ({"hours": 24}, {"minutes": 60}, {"seconds": -1}, {"seconds": 1.5}):
            with self.assertRaises(ValueError):
                hms_seconds(bad)
        response = await self.client.post("/api/priming/plan", json=config(action_gap={"minutes": 61}))
        self.assertEqual(response.status_code, 422)
        zero = await self.client.post("/api/priming/plan", json=config(action_gap={"seconds": 0}))
        self.assertIn("zero_action_gap", [error["code"] for error in zero.json()["errors"]])

    async def test_12_preview_recalculates(self):
        first = (await self.client.post("/api/priming/plan", json=config(recipients_text=names(6)))).json()
        second = (await self.client.post("/api/priming/plan", json=config(recipients_text=names(6),
                                                                           sender_ids=[1, 2]))).json()
        self.assertEqual(len(first["preview"]["rows"]), 3)
        self.assertEqual(len(second["preview"]["rows"]), 2)
        self.assertGreater(second["preview"]["end"], first["preview"]["end"])
        unused = (await self.client.post("/api/priming/plan", json=config(recipients_text=names(2)))).json()
        self.assertEqual([row["sender_id"] for row in unused["preview"]["unused"]], [3])

    async def test_13_working_hours(self):
        window = self.window(all_day=False, work_start="09:00", work_end="18:00")
        evening = datetime(2026, 12, 21, 18, 0)  # 20:00 за Києвом
        self.assertEqual(window.next_allowed(evening), datetime(2026, 12, 22, 7, 0), "наступного дня о 09:00")
        plan = build_plan([1], [f"u{index}" for index in range(3)], start=datetime(2026, 12, 21, 15, 30),
                          start_gap=0, action_gap=3600, window=window, concurrency=1, action_seconds=2)
        self.assertEqual([row["at"].hour for row in plan["actions"]], [15, 7, 8])
        self.assertIn("window_overflow", plan["warnings"])

    async def test_14_working_days(self):
        window = self.window(days=[0])  # лише понеділок
        tuesday = datetime(2026, 12, 22, 10, 0)
        self.assertEqual(window.next_allowed(tuesday), datetime(2026, 12, 27, 22, 0), "понеділок 00:00 за Києвом")
        empty = await self.client.post("/api/priming/plan", json=config(days=[]))
        self.assertIn("window", [error["code"] for error in empty.json()["errors"]])

    async def test_15_timezone(self):
        kyiv = Window.from_config({"timezone": "Europe/Kyiv", "all_day": False, "work_start": "09:00",
                                   "work_end": "10:00"})
        utc = Window.from_config({"timezone": "UTC", "all_day": False, "work_start": "09:00", "work_end": "10:00"})
        moment = datetime(2026, 12, 21, 0, 0)
        self.assertEqual(kyiv.next_allowed(moment), datetime(2026, 12, 21, 7, 0))
        self.assertEqual(utc.next_allowed(moment), datetime(2026, 12, 21, 9, 0))
        bad = await self.client.post("/api/priming/plan", json=config(timezone="Mars/Base"))
        self.assertIn("window", [error["code"] for error in bad.json()["errors"]])

    async def test_16_concurrency_limit(self):
        def overlap(concurrency):
            plan = build_plan([1, 2, 3, 4], [f"u{index}" for index in range(4)], start=START, start_gap=1,
                              action_gap=600, window=self.window(), concurrency=concurrency, action_seconds=45)
            slots = [(row["at"], row["at"] + timedelta(seconds=45)) for row in plan["actions"]]
            return max(sum(begin <= at < end for begin, end in slots) for at, _ in slots)
        self.assertEqual(overlap(1), 1)
        self.assertEqual(overlap(3), 3)
        real = await self.client.post("/api/priming/plan", json=config(mode="real", concurrency=5))
        self.assertIn("real_concurrency", [error["code"] for error in real.json()["errors"]])


class Control(PrimingCase):
    async def long_task(self, **values):
        created = await self.start(sender_ids=[1, 2, 3], recipients_text=names(9),
                                   action_gap={"hours": 1, "minutes": 0, "seconds": 0},
                                   start_gap={"hours": 0, "minutes": 10, "seconds": 0}, **values)
        self.assertEqual(created.status_code, 201, created.text)
        return created.json()["id"]

    async def test_17_18_global_pause_and_resume(self):
        task_id = await self.long_task()
        await self.wait(task_id, check=lambda view: view["counts"]["done"] >= 1)
        paused = await self.client.post(f"/api/priming/tasks/{task_id}/pause")
        self.assertEqual(paused.json()["status"], "paused")
        await asyncio.sleep(0.3)
        frozen = (await self.task(task_id))["counts"]["done"]
        self.clock.jump(4 * 3600)
        await asyncio.sleep(0.3)
        self.assertEqual((await self.task(task_id))["counts"]["done"], frozen, "на паузі дії не виконуються")
        self.assertEqual((await self.client.post(f"/api/priming/tasks/{task_id}/pause")).status_code, 409)
        resumed = await self.client.post(f"/api/priming/tasks/{task_id}/resume")
        self.assertIn(resumed.json()["status"], ("running", "waiting"))
        view = await self.wait(task_id)
        self.assertEqual((view["status"], view["counts"]["done"]), ("completed", 9))

    async def test_19_20_individual_account_pause_and_resume(self):
        task_id = await self.long_task()
        await self.client.post(f"/api/priming/tasks/{task_id}/accounts/2/pause")
        view = await self.wait(task_id, check=lambda view: view["accounts"][0]["remaining"] == 0
                               and view["accounts"][2]["remaining"] == 0 and view["status"] == "waiting")
        paused = view["accounts"][1]
        self.assertEqual((paused["status"], paused["remaining"]), ("paused", 3), "інші акаунти не зупинилися")
        self.assertEqual(view["status"], "waiting")
        await self.client.post(f"/api/priming/tasks/{task_id}/accounts/2/resume")
        view = await self.wait(task_id)
        self.assertEqual(view["counts"]["done"], 9)

    async def test_21_cancellation(self):
        task_id = await self.long_task()
        await self.wait(task_id, check=lambda view: view["counts"]["done"] >= 1)
        await self.client.post(f"/api/priming/tasks/{task_id}/stop")
        view = await self.wait(task_id, ("cancelled",))
        rows = (await self.results(task_id, kind="skipped"))["rows"]
        self.assertTrue(rows and {row["reason"] for row in rows} == {"cancelled"})
        self.assertEqual(view["counts"]["done"] + len(rows), 9)
        self.assertEqual((await self.client.post(f"/api/priming/tasks/{task_id}/resume")).status_code, 409)

    async def test_22_duplicate_submission(self):
        first = await self.start(key="same-request-key-1")
        second = await self.start(key="same-request-key-1")
        self.assertEqual(first.json()["id"], second.json()["id"])
        await self.wait(first.json()["id"])
        self.assertEqual(len(await self.items(first.json()["id"])), 3)

    async def test_23_draft_persistence(self):
        created = (await self.client.post("/api/priming/drafts", json={"name": "Праймінг №1",
                                                                       "config": config()})).json()
        await self.client.put(f"/api/priming/drafts/{created['id']}", json={"config": config(concurrency=3),
                                                                            "autosave": True})
        auto = (await self.client.get(f"/api/priming/drafts/{created['id']}")).json()
        self.assertEqual((auto["config"]["concurrency"], auto["has_previous"]), (3, False),
                         "автозбереження не створює точку відновлення")
        await self.client.put(f"/api/priming/drafts/{created['id']}", json={"config": config(concurrency=1)})
        renamed = (await self.client.put(f"/api/priming/drafts/{created['id']}", json={"name": "Ранковий"})).json()
        self.assertEqual((renamed["name"], renamed["config"]["concurrency"], renamed["has_previous"]),
                         ("Ранковий", 1, True))
        restored = (await self.client.post(f"/api/priming/drafts/{created['id']}/restore-previous")).json()
        self.assertEqual(restored["config"]["concurrency"], 2)
        copy = (await self.client.post(f"/api/priming/drafts/{created['id']}/duplicate")).json()
        self.assertEqual(copy["name"], "Ранковий (копія)")
        await self.restart()
        listed = (await self.client.get("/api/priming/drafts")).json()
        self.assertEqual({row["name"] for row in listed}, {"Ранковий", "Ранковий (копія)"})
        self.assertEqual((await self.client.get("/api/priming/tasks")).json(), [], "чернетка нічого не запускає")
        await self.client.delete(f"/api/priming/drafts/{copy['id']}")
        self.assertEqual(len((await self.client.get("/api/priming/drafts")).json()), 1)

    async def test_24_restart_recovery_simulation(self):
        task_id = await self.long_task()
        await self.wait(task_id, check=lambda view: view["counts"]["done"] >= 2)
        async with self.sessions() as db:  # дія, що виконувалася під час аварії
            item = await db.scalar(select(AccountOperationItem).where(
                AccountOperationItem.job_id == task_id, AccountOperationItem.status == "pending").limit(1))
            item.status = "running"
            await db.commit()
        await self.restart()
        view = await self.task(task_id)
        self.assertEqual((view["status"], view["counts"]["by_status"].get("running")), ("paused", None))
        await self.client.post(f"/api/priming/tasks/{task_id}/resume")
        view = await self.wait(task_id)
        self.assertEqual(view["counts"]["done"], 9)
        self.assertEqual(len({item.key for item in await self.items(task_id)}), 9, "жодного повтору")


class RealTesting(PrimingCase):
    async def real(self, recipients, **values):
        created = await self.start(mode="real", recipients_text="\n".join(f"@{name}" for name in recipients),
                                   action_gap={"hours": 0, "minutes": 1, "seconds": 0}, concurrency=1, **values)
        self.assertEqual(created.status_code, 201, created.text)
        return created.json()["id"]

    async def test_25_ownership_verification_bot_and_accounts(self):
        info = (await self.client.get("/api/priming/batch/info")).json()
        self.assertTrue(info["bot_configured"])
        link = (await self.client.post("/api/priming/batch/recipients/tokens", json={"username": "@Owner_One"})).json()
        token = link["link"].split("start=")[1]
        self.assertTrue(link["link"].startswith("https://t.me/verify_bot?start="))
        other = (await self.client.post("/api/priming/batch/recipients/tokens", json={"username": "owner_two"})).json()
        self.bot.rows = [
            {"update_id": 1, "user_id": 777, "username": "Owner_One", "is_bot": False, "text": f"/start {token}",
             "private": True},
            {"update_id": 2, "user_id": 778, "username": "someone_else", "is_bot": False,
             "text": f"/start {other['link'].split('start=')[1]}", "private": True},
            {"update_id": 3, "user_id": 779, "username": "owner_one", "is_bot": False, "text": "/start wrong-token",
             "private": True},
        ]
        checked = (await self.client.post("/api/priming/batch/recipients/tokens/check")).json()
        self.assertEqual({row["username"]: row["result"] for row in checked["results"]},
                         {"owner_one": "verified", "owner_two": "username_mismatch"})
        again = (await self.client.post("/api/priming/batch/recipients/tokens/check")).json()
        self.assertEqual(again["results"], [], "токен одноразовий, offset зберігається")
        accounts = (await self.client.post("/api/priming/batch/recipients/accounts", json={"account_ids": [5]})).json()
        self.assertEqual(accounts["results"], [{"account_id": 5, "result": "verified", "username": "own_005"}])
        listed = {row["username"]: row for row in (await self.client.get("/api/priming/batch/recipients")).json()}
        self.assertEqual((listed["owner_one"]["telegram_user_id"], listed["own_005"]["method"]), (777, "account"))
        self.bot.configured = False
        refused = await self.client.post("/api/priming/batch/recipients/tokens", json={"username": "x_name1"})
        self.assertEqual(refused.status_code, 409)
        self.assertIn("PRIMING_VERIFY_BOT_TOKEN", refused.json()["detail"])

    async def test_batch_consent_links_saved_for_next_runs(self):
        await self.verify("owner_one")
        made = await self.client.post("/api/priming/batch/recipients/tokens/batch", json={
            "usernames": ["@owner_one", "@Owner_Two", "owner_two", "bad name"]})
        self.assertEqual(made.status_code, 201)
        body = made.json()
        self.assertEqual([row["username"] for row in body["links"]], ["owner_two"], "дублікати й підтверджені — без посилань")
        self.assertEqual(sorted(row["reason"] for row in body["skipped"]), ["invalid", "verified"])
        token = body["links"][0]["link"].split("start=")[1]
        self.bot.rows = [{"update_id": 1, "user_id": 778, "username": "owner_two", "is_bot": False,
                          "text": f"/start {token}", "private": True}]
        checked = (await self.client.post("/api/priming/batch/recipients/tokens/check")).json()
        self.assertEqual([row["result"] for row in checked["results"]], ["verified"])
        self.fake.owners["owner_two"] = 778
        for _ in range(2):  # згода зберігається: повторні запуски без нового підтвердження
            plan = (await self.client.post("/api/priming/plan", json=config(
                mode="real", recipients_text="@owner_one\n@owner_two", action_gap={"minutes": 1}, concurrency=1))).json()
            self.assertEqual((plan["unverified"], plan["verified"]), ([], 2))
        self.bot.configured = False
        refused = await self.client.post("/api/priming/batch/recipients/tokens/batch", json={"usernames": ["x_name1"]})
        self.assertEqual(refused.status_code, 409)

    async def test_26_28_revoked_and_unauthorized_requests(self):
        await self.verify("owner_one", "owner_two")
        plan = (await self.client.post("/api/priming/plan", json=config(
            mode="real", recipients_text="@owner_one\n@stranger_x", action_gap={"minutes": 1}, concurrency=1))).json()
        self.assertEqual(plan["unverified"], ["stranger_x"])
        # Змішаний список: непідтверджений username пропускається із записом у журналі, решта запускається.
        mixed = await self.start(mode="real", recipients_text="@owner_one\n@stranger_x",
                                 action_gap={"minutes": 1}, concurrency=1)
        self.assertEqual(mixed.status_code, 201)
        await self.wait(mixed.json()["id"])
        rows = (await self.results(mixed.json()["id"]))["rows"]
        self.assertEqual([row["recipient"] for row in rows], ["owner_one"], "введений username не є доказом власності")
        self.assertFalse([call for call in self.fake.calls if "stranger_x" in call])
        log = (await self.client.get("/api/priming/events", params={
            "task_id": mixed.json()["id"], "kind": "recipient_skipped"})).json()["rows"]
        self.assertEqual([(row["recipient"], row["category"]) for row in log], [("stranger_x", "unverified")])
        self.fake.calls.clear()
        refused = await self.start(mode="real", recipients_text="@stranger_x", action_gap={"minutes": 1}, concurrency=1)
        self.assertEqual(refused.status_code, 403, "без жодного підтвердженого отримувача завдання не створюється")
        legacy = await self.client.post("/api/priming/tasks", json={"config": config(
            mode="real", recipients_text="@owner_one", action_gap={"minutes": 1}, concurrency=1),
            "confirm": True, "acknowledge_service_records": True})
        self.assertEqual(legacy.status_code, 422, "прапорців підтвердження більше немає: зайве поле відхиляється")
        recipients = {row["username"]: row["id"] for row in (await self.client.get(
            "/api/priming/batch/recipients")).json()}
        await self.client.post(f"/api/priming/batch/recipients/{recipients['owner_two']}/revoke")
        again = await self.start(mode="real", recipients_text="@owner_two", action_gap={"minutes": 1},
                                 concurrency=1)
        self.assertEqual(again.status_code, 403, "відкликане підтвердження не діє")
        # Відкликання під час виконання: дія пропускається перед зверненням до Telegram.
        task_id = await self.real(["owner_one"], sender_ids=[1], start_at=(START + timedelta(hours=2)).isoformat())
        await self.client.post(f"/api/priming/batch/recipients/{recipients['owner_one']}/revoke")
        self.clock.jump(3 * 3600)
        await self.wait(task_id)
        rows = (await self.results(task_id))["rows"]
        self.assertEqual((rows[0]["status"], rows[0]["reason"]), ("skipped", "verification_revoked"))
        self.assertFalse([call for call in self.fake.calls if call[0] == "set"])

    async def test_27_username_reassignment(self):
        await self.verify("owner_one")
        self.fake.owners["owner_one"] = 4242  # username тепер належить іншій людині
        task_id = await self.real(["owner_one"], sender_ids=[1])
        await self.wait(task_id)
        rows = (await self.results(task_id))["rows"]
        self.assertEqual((rows[0]["status"], rows[0]["reason"]), ("failed", "peer_mismatch"))
        self.assertFalse([call for call in self.fake.calls if call[0] == "set"], "нова людина не отримує дій")
        # Нове підтвердження того самого username іншою людиною знімає username зі старого запису.
        link = (await self.client.post("/api/priming/batch/recipients/tokens", json={"username": "owner_one"})).json()
        self.bot.rows = [{"update_id": 1, "user_id": 4242, "username": "owner_one", "is_bot": False, "private": True,
                          "text": f"/start {link['link'].split('start=')[1]}"}]
        await self.client.post("/api/priming/batch/recipients/tokens/check")
        rows = {row["telegram_user_id"]: row for row in (await self.client.get("/api/priming/batch/recipients")).json()}
        self.assertEqual((rows[9000]["username"], rows[9000]["active"], rows[4242]["username"]),
                         (None, False, "owner_one"))

    async def test_29_simulation_makes_no_telegram_requests(self):
        created = await self.start(recipients_text="@будь_хто\n@stranger_one\n@stranger_two")
        self.assertEqual(created.status_code, 422, "некоректний рядок блокує запуск")
        created = await self.start(recipients_text="@stranger_one\n@stranger_two\n@stranger_three")
        view = await self.wait(created.json()["id"])
        self.assertEqual(view["counts"]["done"], 3)
        rows = (await self.results(view["id"]))["rows"]
        self.assertEqual({row["confirmation"] for row in rows}, {"simulated"})
        self.assertEqual(self.fake.calls, [], "симуляція не звертається до Telegram")

    async def test_32_34_timer_restored_and_unconfirmed_recipient_side(self):
        await self.verify("owner_one")  # підтверджено ботом: сесії отримувача немає
        await self.client.post("/api/priming/batch/recipients/accounts", json={"account_ids": [6]})
        task_id = await self.real(["owner_one", "own_006"], sender_ids=[1])
        view = await self.wait(task_id)
        rows = {row["recipient"]: row for row in (await self.results(task_id))["rows"]}
        self.assertEqual(view["status"], "completed")
        self.assertEqual(rows["owner_one"]["confirmation"], "not_checked", "бік отримувача без сесії не вигадується")
        self.assertEqual(rows["owner_one"]["steps"]["dialog_visible"], "not_checked")
        self.assertEqual(rows["own_006"]["confirmation"], "yes", "подію прочитав власний акаунт-отримувач")
        self.assertEqual({row["restored"] for row in rows.values()}, {"yes"})
        self.assertEqual(self.fake.ttl[("380000000001", 9000)], 0)
        self.fake.deliver = False
        await self.client.post("/api/priming/batch/recipients/accounts", json={"account_ids": [7]})
        task_id = await self.real(["own_007"], sender_ids=[2])
        await self.wait(task_id)
        row = (await self.results(task_id))["rows"][0]
        self.assertEqual((row["status"], row["confirmation"]), ("done", "no"), "прийняття запиту ≠ доставка")
        filtered = (await self.client.get("/api/priming/results", params={"kind": "unconfirmed"})).json()
        self.assertEqual({row["recipient"] for row in filtered["rows"]}, {"owner_one", "own_007"})

    async def test_33_restore_failure_and_reconcile(self):
        await self.verify("owner_one")
        self.fake.fail_restore.add("380000000001")
        task_id = await self.real(["owner_one"], sender_ids=[1])
        view = await self.wait(task_id)
        row = (await self.results(task_id))["rows"][0]
        self.assertEqual((view["status"], row["status"], row["restored"]),
                         ("recovery_required", "restore_required", "no"))
        self.assertTrue(row["action"], "власниця отримує інструкцію відновлення")
        self.assertEqual((await self.client.post(f"/api/priming/tasks/{task_id}/resume")).status_code, 409)
        self.fake.fail_restore.clear()
        reconciled = (await self.client.post(f"/api/priming/tasks/{task_id}/reconcile")).json()
        self.assertEqual(reconciled["results"][0]["result"], "restored")
        self.assertEqual(reconciled["task"]["status"], "completed")
        self.assertEqual(self.fake.ttl[("380000000001", 9000)], 0)

    async def test_24_restart_recovery_real_never_replays(self):
        await self.verify("owner_one", "owner_two")
        task_id = await self.real(["owner_one", "owner_two"], sender_ids=[1],
                                  start_at=(START + timedelta(hours=3)).isoformat())
        async with self.sessions() as db:
            item = await db.scalar(select(AccountOperationItem).where(AccountOperationItem.job_id == task_id).limit(1))
            item.status = "running"  # аварія посеред дії
            item.data = {**item.data, "precheck": {"recipient_username": "owner_one", "recipient_user_id": 9000}}
            await db.commit()
        self.fake.ttl[("380000000001", 9000)] = priming.TEST_PERIOD
        await self.restart()
        view = await self.task(task_id)
        self.assertEqual(view["status"], "recovery_required")
        self.assertEqual((await self.client.post(f"/api/priming/tasks/{task_id}/resume")).status_code, 409)
        reconciled = (await self.client.post(f"/api/priming/tasks/{task_id}/reconcile")).json()
        self.assertEqual(reconciled["task"]["status"], "paused")
        rows = {row["recipient"]: row for row in (await self.results(task_id))["rows"]}
        self.assertEqual((rows["owner_one"]["status"], rows["owner_one"]["reason"]), ("failed", "interrupted_restored"))
        self.assertFalse([call for call in self.fake.calls if call[0] == "set" and call[3] != 0],
                         "перервану дію не повторено")

    async def test_35_account_lock_conflict(self):
        await self.verify("owner_one")
        async with self.sessions() as db:
            db.add(CoordinatorTask(id=1, task_type="group_search", status="running", priority=1, account_id=1,
                                   created_at=START))
            await db.commit()
        task_id = await self.real(["owner_one"], sender_ids=[1])
        view = await self.wait(task_id, check=lambda view: view["accounts"][0]["block"] == "account_busy")
        self.assertEqual((view["accounts"][0]["status"], view["counts"]["done"]), ("waiting", 0))
        conflict = await self.start(mode="real", sender_ids=[1], recipients_text="@owner_one",
                                    action_gap={"minutes": 1}, concurrency=1)
        self.assertEqual(conflict.status_code, 409, "акаунт уже в іншому завданні праймінгу")
        async with self.sessions() as db:
            (await db.get(CoordinatorTask, 1)).status = "completed"
            await db.commit()
        self.clock.jump(60)
        view = await self.wait(task_id)
        self.assertEqual(view["counts"]["done"], 1)


class OwnedRecipients(PrimingCase):
    """Власні підключені акаунти розпізнаються автоматично; довільний username — ніколи."""

    async def real_start(self, recipients, **values):
        return await self.start(mode="real", sender_ids=values.pop("sender_ids", [1]), action_gap={"minutes": 1},
                                concurrency=1, recipients_text="\n".join(f"@{name}" for name in recipients), **values)

    async def test_owned_accounts_recognized_and_started_with_one_request(self):
        plan = (await self.client.post("/api/priming/plan", json=config(
            mode="real", sender_ids=[1], recipients_text="@OWN_005\n@own_006", action_gap={"minutes": 1},
            concurrency=1))).json()
        self.assertEqual((plan["errors"], plan["unverified"], plan["verified"], plan["own_accounts"]), ([], [], 2, 2))
        self.assertEqual(self.fake.calls, [], "попередній розклад не звертається до Telegram")
        created = await self.real_start(["own_005", "own_006"])
        self.assertEqual(created.status_code, 201, "один запит без вікон підтвердження")
        self.assertEqual([call for call in self.fake.calls if call[0] == "profile"][:2],
                         [("profile", "380000000005"), ("profile", "380000000006")],
                         "власність перевірено через сесії самих акаунтів-отримувачів")
        listed = {row["username"]: row for row in (await self.client.get("/api/priming/batch/recipients")).json()}
        self.assertEqual((listed["own_005"]["method"], listed["own_005"]["telegram_user_id"], listed["own_005"]["account_id"]),
                         ("account", 5005, 5))
        view = await self.wait(created.json()["id"])
        self.assertEqual(view["counts"]["done"], 2)

    async def test_arbitrary_username_is_never_approved(self):
        plan = (await self.client.post("/api/priming/plan", json=config(
            mode="real", sender_ids=[1], recipients_text="@own_005\n@stranger_x", action_gap={"minutes": 1},
            concurrency=1))).json()
        self.assertEqual((plan["unverified"], plan["errors"]), (["stranger_x"], []))
        started = await self.real_start(["own_005", "stranger_x"])
        self.assertEqual(started.status_code, 201)
        await self.wait(started.json()["id"])
        rows = (await self.results(started.json()["id"]))["rows"]
        self.assertEqual([row["recipient"] for row in rows], ["own_005"])
        self.assertFalse([call for call in self.fake.calls if "stranger_x" in call], "без звернень до Telegram")
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(PrimingRecipient).where(
                PrimingRecipient.username == "stranger_x")), 0, "довільний username не стає підтвердженим")

    async def test_missing_username_is_skipped_without_stopping_task(self):
        self.fake.missing = {"own_005"}  # username зник у Telegram після підтвердження
        started = await self.real_start(["own_005", "own_006"])
        self.assertEqual(started.status_code, 201)
        view = await self.wait(started.json()["id"])
        rows = {row["recipient"]: (row["status"], row["reason"]) for row in (await self.results(view["id"]))["rows"]}
        self.assertEqual(rows["own_005"], ("skipped", "peer_not_found"))
        self.assertEqual(rows["own_006"][0], "done", "решта завдання виконується")

    async def test_stale_username_is_not_trusted(self):
        self.fake.usernames["380000000007"] = "renamed_007"  # у Telegram username акаунта вже інший
        refused = await self.real_start(["own_007"])
        self.assertEqual((refused.status_code, refused.json()["detail"]["unverified"]), (403, ["own_007"]))
        async with self.sessions() as db:
            self.assertEqual((await db.get(TelegramAccount, 7)).username, "renamed_007", "username оновлено з сесії")
        self.assertFalse([call for call in self.fake.calls if call[0] == "set"])

    async def test_disconnected_or_revoked_account_is_not_recognized(self):
        async with self.sessions() as db:
            (await db.get(TelegramAccount, 8)).status = "not_connected"
            await db.commit()
        self.assertEqual((await self.real_start(["own_008"])).status_code, 403, "невідключений акаунт — не доказ")
        started = await self.real_start(["own_009"])
        self.assertEqual(started.status_code, 201)
        await self.wait(started.json()["id"])
        recipient = next(row for row in (await self.client.get("/api/priming/batch/recipients")).json()
                         if row["username"] == "own_009")
        await self.client.post(f"/api/priming/batch/recipients/{recipient['id']}/revoke")
        plan = (await self.client.post("/api/priming/plan", json=config(
            mode="real", sender_ids=[2], recipients_text="@own_009", action_gap={"minutes": 1}, concurrency=1))).json()
        self.assertEqual(plan["unverified"], ["own_009"], "відкликане оператором підтвердження не оживає само")


class SimulationOnlyInTests(PrimingCase):
    simulation = False

    async def test_simulation_refused_outside_tests(self):
        info = (await self.client.get("/api/priming/batch/info")).json()
        self.assertFalse(info["simulation_enabled"])
        plan = (await self.client.post("/api/priming/plan", json=config())).json()
        self.assertEqual(plan["errors"][0]["code"], "simulation_disabled")
        refused = await self.start()
        self.assertEqual((refused.status_code, refused.json()["detail"]["errors"][0]["code"]),
                         (422, "simulation_disabled"))
        default = (await self.client.post("/api/priming/plan", json={
            k: v for k, v in config(sender_ids=[1], recipients_text="@own_002", action_gap={"minutes": 1},
                                    concurrency=1).items() if k != "mode"})).json()
        self.assertEqual(default["errors"], [], "типовий режим — перевірка власних акаунтів")


class ExplicitModeAndContract(PrimingCase):
    """Регресія: новий інтерфейс зі старим процесом сервера мовчки створив симуляцію («Праймінг №2»).
    Режим ніколи не підставляється мовчки, а невідповідність версій відхиляється явною помилкою."""

    async def jobs(self):
        async with self.sessions() as db:
            return list(await db.scalars(select(AccountOperationJob).where(AccountOperationJob.module == "priming_batch")))

    def body(self, **values):
        return config(sender_ids=[1], recipients_text="@own_005", action_gap={"minutes": 1}, concurrency=1, **values)

    async def test_missing_mode_is_rejected_not_substituted(self):
        settings = {key: value for key, value in self.body().items() if key != "mode"}
        refused = await self.client.post("/api/priming/tasks", json={"config": settings, "contract": 3})
        self.assertEqual((refused.status_code, refused.json()["detail"]["errors"][0]["code"]), (422, "mode_missing"))
        self.assertEqual(await self.jobs(), [], "завдання не створено ні в симуляції, ні в реальному режимі")
        self.assertEqual(self.fake.calls, [], "жодних звернень до Telegram")

    async def test_contract_mismatch_is_rejected(self):
        self.assertEqual((await self.client.get("/api/priming/batch/info")).json()["contract"], 3)
        refused = await self.client.post("/api/priming/tasks", json={"config": self.body(mode="real"), "contract": 2})
        self.assertEqual((refused.status_code, refused.json()["detail"]["errors"][0]["code"]), (409, "contract_mismatch"))
        self.assertEqual(await self.jobs(), [])
        self.assertEqual(self.fake.calls, [])

    async def test_real_task_persisted_executed_and_rendered_as_real(self):
        created = await self.client.post("/api/priming/tasks", json={
            "config": self.body(mode="real"), "contract": 3, "request_key": "regression-real-1"})
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["mode"], "real")
        [job] = await self.jobs()
        self.assertEqual(job.payload["mode"], "real", "у базі збережено реальний режим")
        view = await self.wait(job.id)
        self.assertEqual((view["mode"], view["status"], view["counts"]["done"], view["counts"]["confirmed"]),
                         ("real", "completed", 1, 1))
        self.assertTrue([call for call in self.fake.calls if call[0] == "set"], "дію виконано через підмінний Telegram")
        [row] = (await self.results(job.id))["rows"]
        self.assertEqual((row["mode"], row["confirmation"], row["restored"]), ("real", "yes", "yes"))
        history = (await self.client.get("/api/priming/tasks")).json()
        self.assertEqual([task["mode"] for task in history], ["real"])
        started = (await self.client.get("/api/priming/events", params={"task_id": job.id, "kind": "started"})).json()
        self.assertEqual(started["rows"][0]["detail"]["mode"], "real")
        text = (await self.client.get("/api/priming/results.csv", params={"task_id": job.id})).content.decode("utf-8-sig")
        self.assertIn("Перевірка власних акаунтів", text)
        self.assertNotIn("Симуляція", text)

    async def test_simulation_history_kept_and_never_restored_into_drafts(self):
        simulated = await self.client.post("/api/priming/tasks", json={"config": self.body(mode="simulation")})
        self.assertEqual(simulated.status_code, 201)
        view = await self.wait(simulated.json()["id"])
        self.assertEqual(view["mode"], "simulation", "історичний запис симуляції зберігає мітку")
        [row] = (await self.results(view["id"]))["rows"]
        self.assertEqual((row["mode"], row["confirmation"]), ("simulation", "simulated"))
        self.assertFalse([call for call in self.fake.calls if call[0] == "set"], "симуляція не звертається до Telegram")
        copy = (await self.client.post(f"/api/priming/tasks/{view['id']}/duplicate")).json()
        self.assertNotIn("mode", copy["config"], "копія симуляції не переносить режим")
        legacy = (await self.client.post("/api/priming/drafts", json={
            "name": "Стара чернетка", "config": {**self.body(), "mode": "simulation"}})).json()
        opened = (await self.client.get(f"/api/priming/drafts/{legacy['id']}")).json()
        self.assertNotIn("mode", opened["config"], "стара чернетка не відновлює симуляцію")
        self.assertEqual(len(await self.jobs()), 1, "відкриття чернеток нічого не запускає")


class ReportsAndLog(PrimingCase):
    async def test_30_result_export(self):
        created = await self.start(name="=HYPERLINK(1)", recipients_text="@alpha_one\n@bravo_two")
        await self.wait(created.json()["id"])
        csv_body = (await self.client.get("/api/priming/results.csv",
                                          params={"task_id": created.json()["id"]})).content
        self.assertTrue(csv_body.startswith(b"\xef\xbb\xbf"))
        text = csv_body.decode("utf-8-sig")
        self.assertTrue(text.startswith("№;Завдання;Режим;Отримувач;Відправник"))
        self.assertIn("'=HYPERLINK(1)", text, "захист від формул")
        self.assertIn("\r\n", text)
        txt = (await self.client.get("/api/priming/results.txt", params={"task_id": created.json()["id"]})).text
        self.assertEqual(txt.split("\n"), ["@alpha_one — Виконано · Симуляція", "@bravo_two — Виконано · Симуляція"])

    async def test_31_event_log_filtering(self):
        created = await self.start(sender_ids=[1, 2], recipients_text=names(4))
        task_id = created.json()["id"]
        await self.client.post(f"/api/priming/tasks/{task_id}/accounts/2/pause")
        await self.client.post(f"/api/priming/tasks/{task_id}/accounts/2/resume")
        await self.wait(task_id)
        log = (await self.client.get("/api/priming/events", params={"task_id": task_id})).json()
        self.assertIn("action_done", log["kinds"])
        by_account = (await self.client.get("/api/priming/events", params={"account_id": 2})).json()
        self.assertTrue(by_account["rows"] and all(row["account_id"] == 2 for row in by_account["rows"]))
        done = (await self.client.get("/api/priming/events", params={"kind": "action_done"})).json()
        self.assertEqual(done["total"], 4)
        self.assertTrue(all(row["level"] == "success" and row["recipient"] for row in done["rows"]))
        warnings = (await self.client.get("/api/priming/events", params={"level": "warning"})).json()
        self.assertEqual({row["kind"] for row in warnings["rows"]}, {"account_paused"})
        later = (await self.client.get("/api/priming/events", params={"since": "2099-01-01T00:00:00"})).json()
        self.assertEqual(later["total"], 0)
        exported = (await self.client.get("/api/priming/events.csv", params={"kind": "action_done"})).text
        self.assertEqual(len(exported.strip().splitlines()), 5)
        history = (await self.client.get("/api/priming/tasks")).json()[0]
        self.assertEqual((history["counts"]["done"], history["mode"], history["senders"]), (4, "simulation", 2))
        copy = (await self.client.post(f"/api/priming/tasks/{task_id}/duplicate")).json()
        self.assertEqual(copy["config"]["sender_ids"], [1, 2])
        self.assertEqual((await self.client.delete(f"/api/priming/tasks/{task_id}")).status_code, 422)
        self.assertEqual((await self.client.delete(f"/api/priming/tasks/{task_id}",
                                                   params={"confirm": True})).status_code, 204)
        self.assertEqual((await self.client.get("/api/priming/tasks")).json(), [])


class SyntheticSchedule(PrimingCase):
    accounts = 10

    async def test_10_senders_100_recipients_pause_restart_and_failure(self):
        recipients = [f"owner_{index:03d}" for index in range(100)]
        await self.verify(*recipients)
        self.fake.unauthorized.add("380000000004")  # окремий акаунт зі збоєм сесії
        created = await self.start(mode="real", sender_ids=list(range(1, 11)),
                                   recipients_text="\n".join(f"@{name}" for name in recipients),
                                   start_gap={"hours": 0, "minutes": 0, "seconds": 20},
                                   action_gap={"hours": 0, "minutes": 2, "seconds": 0}, concurrency=3)
        self.assertEqual(created.status_code, 201, created.text)
        task_id = created.json()["id"]
        await self.client.post(f"/api/priming/tasks/{task_id}/accounts/7/pause")
        # Перший старт акаунта 7 міг початися до паузи: дія в процесі завершується, нові не беруться.
        held = sum(item.account_id == 7 and item.status == "pending" for item in await self.items(task_id))
        self.assertGreaterEqual(held, 9)
        await self.wait(task_id, check=lambda view: view["counts"]["done"] >= 30)
        await self.client.post(f"/api/priming/tasks/{task_id}/pause")
        await self.client.post(f"/api/priming/tasks/{task_id}/resume")
        await self.wait(task_id, check=lambda view: view["counts"]["done"] >= 50)
        await self.restart()
        view = await self.task(task_id)
        self.assertIn(view["status"], ("paused", "recovery_required"))
        if view["status"] == "recovery_required":
            await self.client.post(f"/api/priming/tasks/{task_id}/reconcile")
        await self.client.post(f"/api/priming/tasks/{task_id}/resume")
        view = await self.wait(task_id, check=lambda view: all(
            row["remaining"] == 0 for row in view["accounts"] if row["account_id"] not in (4, 7)), limit=60)
        accounts = {row["account_id"]: row for row in view["accounts"]}
        self.assertEqual((accounts[7]["status"], accounts[7]["remaining"]), ("paused", held), "пауза акаунта зберігається")
        self.assertEqual((accounts[4]["status"], accounts[4]["block"]), ("unavailable", "account_unauthorized"))
        await self.client.post(f"/api/priming/tasks/{task_id}/accounts/4/stop")
        await self.client.post(f"/api/priming/tasks/{task_id}/accounts/7/resume")
        view = await self.wait(task_id, limit=60)
        enabled = [call[2] for call in self.fake.calls if call[0] == "set" and call[3] == priming.TEST_PERIOD]
        self.assertEqual(len(enabled), len(set(enabled)), "жоден отримувач не оброблений двічі")
        items = await self.items(task_id)
        self.assertEqual(len({item.data["recipient"] for item in items}), 100)
        counts = view["counts"]
        self.assertEqual(counts["done"] + counts["errors"] + counts["skipped"] + counts["remaining"], 100)
        self.assertEqual(counts["remaining"], 0)
        self.assertEqual(counts["skipped"], 10, "дії зупиненого акаунта не передано іншим")
        starts = {}
        for item in items:
            if item.status == "done":
                starts.setdefault(item.account_id, []).append(datetime.fromisoformat(item.data["started_at"]))
        for account_id, moments in starts.items():
            moments.sort()
            self.assertTrue(all((b - a).total_seconds() >= 120 for a, b in zip(moments, moments[1:])),
                            f"пауза між діями акаунта {account_id}")
        await self.restart()
        persisted = await self.task(task_id)
        self.assertEqual(persisted["counts"]["done"], counts["done"], "результати збережено")
        # Симуляція того самого масштабу — нуль звернень до Telegram.
        self.fake.calls.clear()
        sim = await self.start(sender_ids=list(range(1, 11)), recipients_text=names(100, "sim"),
                               start_gap={"hours": 0, "minutes": 0, "seconds": 5},
                               action_gap={"hours": 0, "minutes": 1, "seconds": 0}, concurrency=10)
        view = await self.wait(sim.json()["id"], limit=60)
        self.assertEqual(view["counts"]["done"], 100)
        self.assertEqual(self.fake.calls, [])


if __name__ == "__main__":
    unittest.main()

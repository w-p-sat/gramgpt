import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from mailing_models import MailingGroupLanguage, MailingSlot
from models import PublicationPlan, TelegramAccountChat, TelegramChat
from telegram_service import DialogSyncError
from test_mailing_api import CHAT, MailingAPITests

G1, G2, G3, G4, G5 = -50001, -50002, -50003, -50004, -50005
ALL_DAYS = [{"weekday": day, "start": "08:00", "end": "20:00"} for day in range(7)]
UK = ["Шукаємо працівників на склад, робота щодня", "Пропонуємо роботу, графік зручний, зателефонуйте",
      "Доброго дня, потрібно працівників також на завтра"]
# Фікстури MailingAPITests без його власних тестів.
Fixtures = type("Fixtures", (MailingAPITests,), {
    name: None for name in dir(MailingAPITests) if name.startswith("test_")})


class MailingScheduleTests(Fixtures):
    """Спільний час старту не означає одночасну публікацію; мова груп визначається з історії Telegram."""

    async def add_groups(self, readers):
        now = self.aware_now().replace(tzinfo=None)
        async with self.sessions() as db:
            db.add_all(TelegramChat(telegram_chat_id=chat_id, title=f"Група {chat_id}", chat_type="supergroup",
                                    observed_at=now) for chat_id in readers)
            await db.flush()
            db.add_all(TelegramAccountChat(account_id=account, telegram_chat_id=chat_id, active=True, last_seen_at=now,
                                           rights={"can_read": True, "can_send_text": True})
                       for chat_id, accounts in readers.items() for account in accounts)
            await db.commit()

    async def approve_all(self, client, chat_ids):
        result = await self.request(client, "POST", "/sources/approvals", json={
            "chat_ids": chat_ids, "confirm_rules_allow_vacancies": True})
        self.assertEqual(result["pending"], 0, result)

    async def test_account_groups_are_spread_by_interval_and_working_hours(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups({G1: (2,), G2: (2,)})
            await self.approve_all(client, [G1, G2])
            day = (self.aware_now() + timedelta(days=2)).date()
            start = datetime(day.year, day.month, day.day, 18, tzinfo=timezone.utc)
            profile = await self.profile(client, chat_ids=[CHAT, G1, G2], scheduled_at=start.isoformat(),
                                         account_min_interval_minutes=121, min_interval_minutes=306,
                                         max_groups_per_account=5, daily_posts_per_account=5,
                                         hours={"timezone": "UTC", "windows": ALL_DAYS}, enabled=True)
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(preview["eligible"], preview)
            times = sorted(datetime.fromisoformat(item["scheduled_at"]) for item in preview["sources"])
            # 18:00; +121 хв виходить за робочі години (20:00) — наступного дня з 08:00, далі +121 хв.
            self.assertEqual(times, [start, start + timedelta(hours=14), start + timedelta(hours=16, minutes=1)])
            self.assertTrue(all(not item["errors"] for item in preview["sources"]))
            self.assertEqual((preview["schedule_start"], preview["schedule_end"]),
                             (times[0].isoformat(), times[-1].isoformat()))
            # Налаштування профілю не змінюються.
            saved = await self.request(client, "GET", f"/profiles/{profile['id']}")
            self.assertEqual((saved["account_min_interval_minutes"], saved["min_interval_minutes"],
                              saved["scheduled_at"][:16]), (121, 306, start.isoformat()[:16]))
            run = await self.start(client, profile)
            async with self.sessions() as db:
                planned = sorted(await db.scalars(select(PublicationPlan.scheduled_at).join(MailingSlot).where(
                    MailingSlot.run_id == run["id"])))
            self.assertEqual(planned, [time.replace(tzinfo=None) for time in times])
            self.sender.assert_not_awaited()

    async def test_group_language_is_detected_from_available_history(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups({G1: (2,), G2: (2,), G3: (), G4: (1,), G5: (2,)})
            await self.approve_all(client, [G1, G2, G3, G4, G5])
            async with self.sessions() as db:
                db.add(MailingGroupLanguage(chat_id=G5, manual="ru"))
                await db.commit()
            materials = [{"id": "a" * 32, "name": "UA", "text": UK[0], "language": "uk"},
                         {"id": "b" * 32, "name": "RU", "text": "Ищем работников на склад", "language": "ru"}]
            profile = await self.profile(client, account_ids=[1, 2], chat_ids=[G1, G2, G3, G4, G5],
                                         library_materials=materials, material_selection="ordered",
                                         auto_publication_language=True, enabled=True)
            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            reasons = {item["chat_id"]: item["language_reason"] for item in preview["sources"]}
            self.assertEqual(reasons, {G1: "language_not_analyzed", G2: "language_not_analyzed",
                                       G3: "language_not_analyzed", G4: "language_not_analyzed", G5: None})

            async def history(phone, chat_id):
                if phone == "0000001":
                    raise DialogSyncError("rate_limit", 600, scope="account")
                return {G1: UK, G2: ["ok"]}[chat_id]

            read = self.enterContext(patch("mailing_group_language.read_group_texts", AsyncMock(side_effect=history)))
            self.enterContext(patch("mailing_group_language.READ_PAUSE", 0.01))
            path = f"/profiles/{profile['id']}/languages/detect"
            await self.request(client, "POST", path, 422, json={})
            job = await self.request(client, "POST", path, 202, json={"confirm": True})
            self.assertEqual(job["total"], 3)
            async with asyncio.timeout(10):
                while job["status"] in ("running", "stopping"):
                    await asyncio.sleep(0.02)
                    job = await self.request(client, "GET", path)
            self.assertEqual(job["status"], "finished")
            self.assertEqual((job["checked"], job["detected"]), (3, 1))
            self.assertEqual(job["reasons"], {"language_no_reader": 1, "language_few_messages": 1,
                                              "language_flood_wait": 1})
            # Група обмеженого акаунта не передається іншому акаунту; учасники групи читають лише свої групи.
            self.assertEqual(sorted((call.args[0], call.args[1]) for call in read.await_args_list),
                             [("0000001", G4), ("0000002", G2), ("0000002", G1)])

            preview = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            sources = {item["chat_id"]: item for item in preview["sources"]}
            self.assertEqual(sources[G1]["group_language"], "uk")
            self.assertIsNone(sources[G1]["language_reason"])
            self.assertEqual(sources[G1]["library_material"]["id"], "a" * 32)
            self.assertEqual({chat: sources[chat]["language_reason"] for chat in (G2, G3, G4)},
                             {G2: "language_few_messages", G3: "language_no_reader", G4: "language_flood_wait"})
            self.assertEqual(sources[G5]["group_language"], "ru")
            async with self.sessions() as db:
                self.assertEqual((await db.get(MailingGroupLanguage, G5)).manual, "ru")
            self.sender.assert_not_awaited()


class HistoryReadTests(unittest.IsolatedAsyncioTestCase):
    """Читання історії: лише тексти, без збереження; FloodWait обмежує акаунт."""

    def client(self, messages=(), error=None):
        class Message:
            def __init__(self, text):
                self.message = text

        class Client:
            disconnected = False

            async def connect(self):
                pass

            async def is_user_authorized(self):
                return True

            async def get_entity(self, reference):
                if error:
                    raise error
                return reference

            async def iter_messages(self, entity, limit):
                for text in list(messages)[:limit]:
                    yield Message(text)

            async def disconnect(self):
                Client.disconnected = True
        return Client()

    async def test_reads_texts_and_reports_limits(self):
        from telethon import errors
        import mailing_group_language as module
        self.enterContext(patch.object(module, "get_peer_id", lambda entity: entity))
        client = self.client(["Перше", "", "Друге"])
        with patch.object(module, "telegram_client", lambda phone: client):
            self.assertEqual(await module.read_group_texts("+380000000001", G1), ["Перше", "Друге"])
        self.assertTrue(type(client).disconnected)
        with patch.object(module, "telegram_client", lambda phone: self.client(error=errors.ChannelPrivateError(None))):
            self.assertIsNone(await module.read_group_texts("+380000000002", G1))
        flood = errors.FloodWaitError(None, capture=120)
        with patch.object(module, "telegram_client", lambda phone: self.client(error=flood)):
            with self.assertRaises(DialogSyncError) as raised:
                await module.read_group_texts("+380000000003", G1)
        self.assertEqual((raised.exception.category, raised.exception.scope), ("rate_limit", "account"))
        # Поки діє обмеження, повторне читання тим самим акаунтом не надсилає запит до Telegram.
        with patch.object(module, "telegram_client", side_effect=AssertionError("request")):
            with self.assertRaises(DialogSyncError):
                await module.read_group_texts("+380000000003", G1)


del MailingAPITests, Fixtures


if __name__ == "__main__":
    unittest.main()

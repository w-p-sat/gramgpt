"""Антиспам-статуси, папки акаунтів і журнал запуску, згрупований за акаунтами. Лише підмінні клієнти."""

import asyncio
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select, update
from telethon.errors import UserBannedInChannelError

from account_antispam import parse_spambot_reply, parse_until
from mailing_models import MailingAssignment, MailingSlot
from models import (
    CoordinatorRestriction, PublicationPlan, TelegramAccount, TelegramAccountAntispamEvent,
    TelegramAccountChat, TelegramAccountFolderMember,
)
from telegram_service import DialogSyncError
from test_mailing_api import CHAT
from test_mailing_groups import SECOND, MailingGroupsAPITests

REPLIES = {
    "en_clear": "Good news, no limits are currently applied to your account. You're free as a bird!",
    "en_until": ("I'm afraid some Telegram users found your messages annoying and forwarded them to our team of "
                 "moderators for inspection. The moderators have confirmed the report and your account is now "
                 "limited until 25 Dec 2026, 14:23 UTC."),
    "en_open": ("Unfortunately, some actions can trigger a harsh response from our anti-spam systems. If you think "
                "that this is the case with you, you can submit a complaint to our moderators."),
    "ru_clear": "Ваш аккаунт свободен от каких-либо ограничений.",
    "ru_until": ("К сожалению, иногда наша антиспам-система излишне сурово реагирует на некоторые действия. "
                 "Ограничения будут автоматически сняты 3 янв. 2027, 10:05 UTC."),
    "uk_clear": "Добрі новини: на ваш акаунт не накладено жодних обмежень. Ви вільні, як птах!",
    "uk_until": "На жаль, ваш акаунт обмежено до 7 груд. 2026, 09:00 UTC.",
    "ar_clear": "أخبار جيدة، لا توجد قيود مطبقة على حسابك حاليًا. أنت حر طليق!",
    "ar_until": "للأسف، حسابك مقيد. سيتم رفع القيود تلقائيًا في ٢٥ ديسمبر ٢٠٢٦، ١٤:٠٠",
    "es_clear": "Buenas noticias, no hay límites aplicados a tu cuenta.",
    "de_until": "Dein Konto ist bis 25.12.2026 eingeschränkt.",
    "frozen": "Your account was frozen for violations of the Telegram Terms of Service.",
    "menu": "Hello! Choose an option below.",
}


class SpamBotReplyTests(unittest.TestCase):
    def test_multilingual_replies_and_dates(self):
        expected = {
            "en_clear": ("clear", None), "ru_clear": ("clear", None), "uk_clear": ("clear", None),
            "ar_clear": ("clear", None), "es_clear": ("clear", None),
            "en_until": ("spam_block", datetime(2026, 12, 25, 14, 23)),
            "ru_until": ("spam_block", datetime(2027, 1, 3, 10, 5)),
            "uk_until": ("spam_block", datetime(2026, 12, 7, 9, 0)),
            "ar_until": ("spam_block", datetime(2026, 12, 25, 14, 0)),
            "de_until": ("spam_block", datetime(2026, 12, 25)),
            # Без дати — SpamBlock без зазначеного завершення, а не підтверджене довічне блокування.
            "en_open": ("spam_block", None),
            "frozen": ("banned", None),
        }
        for key, (state, until) in expected.items():
            with self.subTest(key):
                verdict = parse_spambot_reply(REPLIES[key])
                self.assertEqual((verdict.state, verdict.until), (state, until))
        self.assertEqual(parse_spambot_reply(REPLIES["en_until"]).reason, "user_reports")
        self.assertEqual(parse_spambot_reply(REPLIES["en_open"]).reason, "antispam_system")

    def test_frozen_account_error_is_an_account_restriction(self):
        from telethon.errors import rpc_message_to_error
        from telethon.tl.types import RpcError
        from mailing_groups import telegram_error_code, telegram_failure
        # Так Telethon перетворює відповідь сервера: окремий клас, message = «FLOOD».
        frozen = rpc_message_to_error(RpcError(420, "FROZEN_METHOD_INVALID"), None)
        self.assertEqual(telegram_failure(frozen), ("account_frozen", "account"))
        self.assertEqual(telegram_error_code(frozen), "FROZEN_METHOD_INVALID")
        banned = rpc_message_to_error(RpcError(400, "USER_BANNED_IN_CHANNEL"), None)
        self.assertEqual((telegram_failure(banned), telegram_error_code(banned)),
                         (("account_banned", "account"), "USER_BANNED_IN_CHANNEL"))
        unknown = rpc_message_to_error(RpcError(400, "SOMETHING_NEW"), None)
        self.assertIsNone(telegram_failure(unknown))
        self.assertEqual(telegram_error_code(unknown), "SOMETHING_NEW")
        self.assertEqual(telegram_error_code(TimeoutError()), "TimeoutError")

    def test_unrecognized_reply_is_never_clear(self):
        for text in (REPLIES["menu"], "", None, "   ", "🤖"):
            self.assertEqual(parse_spambot_reply(text).state, "unrecognized")
        # Ознаки обмеження мають пріоритет над загальними фразами.
        mixed = "Good news... but your account is now limited until 1 Jan 2027."
        self.assertEqual(parse_spambot_reply(mixed).state, "spam_block")
        self.assertIsNone(parse_until("limited until sometime later"))


Fixtures = type("Fixtures", (MailingGroupsAPITests,), {
    name: None for name in dir(MailingGroupsAPITests) if name.startswith("test_")})


class AccountStatusAPITests(Fixtures):
    async def wait_check(self, client):
        async with asyncio.timeout(10):
            while True:
                job = await self.request(client, "GET", "/account-status/check", base="/api")
                if job["status"] != "running":
                    return job
                await asyncio.sleep(0.02)

    async def statuses(self, client):
        result = await self.request(client, "GET", "/account-status", base="/api")
        return {row["id"]: row for row in result["accounts"]}

    async def check(self, client, replies, **body):
        async def ask(phone):
            reply = replies[phone]
            if isinstance(reply, Exception):
                raise reply
            return reply
        with patch("account_antispam.ask_spambot", AsyncMock(side_effect=ask)), patch("account_antispam.CHECK_PAUSE", 0):
            await self.request(client, "POST", "/account-status/check", base="/api", json=body or {"all": True})
            return await self.wait_check(client)

    async def test_connected_account_is_not_assumed_clear_and_checks_keep_history(self):
        async with self.backend() as (client, _):
            await self.seed(client, accounts=3)
            async with self.sessions() as db:
                await db.execute(update(TelegramAccount).where(TelegramAccount.id == 3).values(status="not_connected"))
                await db.commit()
            rows = await self.statuses(client)
            self.assertEqual({key: (row["status"], row["tone"], row["connection"]) for key, row in rows.items()}, {
                1: ("unchecked", "grey", "connected"), 2: ("unchecked", "grey", "connected"),
                3: ("not_connected", "grey", "not_connected")})
            dashboard = await self.request(client, "GET", "/account-dashboard", base="/api")
            self.assertEqual(dashboard["counts"]["spam_block"], 0)

            await self.request(client, "POST", "/account-status/check", 422, base="/api", json={})
            replies = {"0000001": REPLIES["ru_until"], "0000002": REPLIES["menu"]}
            job = await self.check(client, replies)
            self.assertEqual(job["results"], {"1": "spam_block", "2": "unrecognized_reply", "3": "not_connected"})
            rows = await self.statuses(client)
            self.assertEqual((rows[1]["status"], rows[1]["tone"], rows[1]["antispam"]["until"]),
                             ("spam_block_until", "red", "2027-01-03T10:05:00+00:00"))
            self.assertEqual(rows[1]["antispam"]["source"], "spambot")
            self.assertTrue(rows[1]["publication_blocked"])
            self.assertEqual((rows[2]["status"], rows[2]["antispam"]["reason"]), ("check_failed", "unrecognized_reply"))
            self.assertEqual(rows[3]["antispam"]["state"], "check_failed")

            # Невдала повторна перевірка (FloodWait) не знімає підтверджений SpamBlock.
            replies = {"0000001": DialogSyncError("rate_limit", 30, scope="account"), "0000002": REPLIES["uk_clear"]}
            await self.check(client, replies, account_ids=[1, 2])
            rows = await self.statuses(client)
            self.assertEqual(rows[1]["status"], "spam_block_until")
            self.assertEqual(rows[1]["antispam"]["attempt_error"], "flood_wait")
            self.assertEqual((rows[2]["status"], rows[2]["tone"]), ("clear", "green"))

            # Повтор того самого результату не дублює історію.
            await self.check(client, {"0000002": REPLIES["en_clear"]}, account_ids=[2])
            history = await self.request(client, "GET", "/account-status/2/history", base="/api")
            self.assertEqual([item["state"] for item in history], ["clear", "check_failed"])
            dashboard = await self.request(client, "GET", "/account-dashboard", base="/api")
            self.assertEqual(dashboard["counts"]["spam_block"], 1)
            filtered = await self.request(client, "GET", "/account-dashboard", base="/api", params={"state": "spam_block"})
            self.assertEqual([row["id"] for row in filtered["accounts"]], [1])

            # Ручне внесення підтвердженого результату та повторний запуск під час перевірки.
            manual = await self.request(client, "PUT", "/account-status/2", base="/api",
                                        json={"state": "spam_block", "reason": "user_reports"})
            self.assertEqual((manual["status"], manual["antispam"]["source"]), ("spam_block", "manual"))
            await self.request(client, "PUT", "/account-status/2", 422, base="/api",
                               json={"state": "clear", "until": "2027-01-01T00:00:00Z"})
            slow = asyncio.Event()

            async def wait(_):
                await slow.wait()
                return REPLIES["en_clear"]
            with patch("account_antispam.ask_spambot", AsyncMock(side_effect=wait)):
                await self.request(client, "POST", "/account-status/check", base="/api", json={"account_ids": [2]})
                await self.request(client, "POST", "/account-status/check", 409, base="/api", json={"all": True})
                slow.set()
                await self.wait_check(client)
        self.sender.assert_not_awaited()

    async def test_status_survives_restart_and_restrictions_need_reliable_confirmation(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.check(client, {"0000001": REPLIES["en_open"], "0000002": REPLIES["ar_clear"]})
        # Новий екземпляр застосунку читає той самий стан з SQLite.
        async with self.backend() as (client, _):
            rows = await self.statuses(client)
            self.assertEqual((rows[1]["status"], rows[2]["status"]), ("spam_block", "clear"))
            async with self.sessions() as db:
                self.assertEqual(await db.scalar(select(func.count()).select_from(TelegramAccountAntispamEvent)), 2)

    async def test_publication_error_becomes_status_and_blocked_account_is_not_rerouted(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_chat(client, SECOND, "second_group", accounts=(1,))
            self.sender.side_effect = UserBannedInChannelError(request=None)
            _, run = await self.live(client, account_ids=[1, 2], chat_ids=[SECOND])
            await self.request(client, "POST", "/coordinator/start", base="/api")
            await self.wait_plans(lambda rows: any(row.status == "failed" for row in rows))
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            rows = await self.statuses(client)
            # USER_BANNED_IN_CHANNEL — відмова антиспам-системи в групах, а не «підключений і без обмежень».
            self.assertEqual((rows[1]["status"], rows[1]["antispam"]["source"], rows[1]["antispam"]["reason"]),
                             ("spam_block", "telegram_error", "user_banned_in_channel"))
            journal = await self.request(client, "GET", f"/runs/{run['id']}/journal")
            self.assertEqual(journal[0]["account_status"]["status"], "spam_block")
            self.assertEqual(journal[0]["rows"][0]["failure_reason"], "account_banned")
            self.assertEqual(journal[0]["rows"][0]["telegram_error"], "USER_BANNED_IN_CHANNEL")

            # Підтвердження від @SpamBot знімає обмеження координатора; втрату авторизації не знімає.
            await self.check(client, {"0000001": REPLIES["en_clear"], "0000002": REPLIES["en_clear"]})
            async with self.sessions() as db:
                restriction = await db.scalar(select(CoordinatorRestriction))
                self.assertIsNotNone(restriction.recovered_at)
            self.assertEqual((await self.statuses(client))[1]["status"], "clear")

    async def test_confirmed_spam_block_stops_publications_without_rerouting(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_chat(client, SECOND, "second_group")
            self.sender.side_effect = None
            self.sender.return_value = 501
            _, run = await self.live(client, account_ids=[1, 2], chat_ids=[CHAT, SECOND])
            async with self.sessions() as db:
                owners = {row.chat_id: row.account_id for row in await db.scalars(select(MailingAssignment))}
                tasks = await db.execute(select(func.count()).select_from(MailingSlot))
                self.assertEqual(tasks.scalar(), 2)
            # Акаунт 1 має підтверджений SpamBlock (внесено оператором після перевірки @SpamBot).
            await self.request(client, "PUT", "/account-status/1", base="/api", json={"state": "spam_block"})
            await self.request(client, "POST", "/coordinator/start", base="/api")
            plans = await self.wait_plans(lambda rows: any(row.status == "published" for row in rows))
            await asyncio.sleep(0.5)
            await self.request(client, "POST", "/coordinator/stop", base="/api")
            async with self.sessions() as db:
                plans = {plan.chat_id: (plan.status, plan.account_id) for plan in await db.scalars(select(PublicationPlan))}
                after = {row.chat_id: row.account_id for row in await db.scalars(select(MailingAssignment))}
            self.assertEqual(sorted(owners.values()), [1, 2])
            self.assertEqual(after, owners)
            blocked = next(chat for chat, owner in owners.items() if owner == 1)
            published = [chat for chat, (status, _) in plans.items() if status == "published"]
            self.assertEqual(len(published), 1)
            self.assertEqual(plans[published[0]][1], 2)
            # Група заблокованого акаунта чекає, а не передається акаунту 2.
            self.assertEqual(plans[blocked], ("planned", None))
            self.assertEqual(self.sender.await_count, 1)
            journal = await self.request(client, "GET", f"/runs/{run['id']}/journal")
            self.assertEqual(sum(item["published"] for item in journal), 1)
            self.assertEqual(sum(item["queued"] for item in journal), 1)

    async def test_folders_are_only_a_view_of_accounts(self):
        async with self.backend() as (client, _):
            await self.seed(client, accounts=4)
            async with self.sessions() as db:
                chats_before = await db.scalar(select(func.count()).select_from(TelegramAccountChat))
            api = {"base": "/api"}
            spam = await self.request(client, "POST", "/account-folders", 201, json={"name": "  SpamBlock  "}, **api)
            reserve = await self.request(client, "POST", "/account-folders", 201, json={"name": "Резерв"}, **api)
            self.assertEqual(spam["name"], "SpamBlock")
            await self.request(client, "POST", "/account-folders", 409, json={"name": "spamblock"}, **api)
            await self.request(client, "POST", "/account-folders", 422, json={"name": "   "}, **api)
            renamed = await self.request(client, "PATCH", f"/account-folders/{reserve['id']}",
                                         json={"name": "Польща"}, **api)
            self.assertEqual(renamed["name"], "Польща")
            moved = await self.request(client, "POST", "/account-folders/move",
                                       json={"account_ids": [1, 2, 3], "folder_id": spam["id"]}, **api)
            self.assertEqual((moved["moved"], moved["unfiled"]), (3, 1))
            moved = await self.request(client, "POST", "/account-folders/move",
                                       json={"account_ids": [3, 3], "folder_id": reserve["id"]}, **api)
            counts = {item["name"]: item["count"] for item in moved["folders"]}
            self.assertEqual(counts, {"SpamBlock": 2, "Польща": 1})
            await self.request(client, "POST", "/account-folders/move", 422,
                               json={"account_ids": [1, 99], "folder_id": spam["id"]}, **api)
            await self.request(client, "POST", "/account-folders/move", 404,
                               json={"account_ids": [1], "folder_id": 999}, **api)
            removed = await self.request(client, "POST", "/account-folders/move",
                                         json={"account_ids": [2], "folder_id": None}, **api)
            self.assertEqual(removed["unfiled"], 2)
            statuses = await self.statuses(client)
            self.assertEqual({key: row["folder_id"] for key, row in statuses.items()},
                             {1: spam["id"], 2: None, 3: reserve["id"], 4: None})
            deleted = await self.request(client, "DELETE", f"/account-folders/{spam['id']}", **api)
            self.assertEqual(deleted["released"], 1)
        async with self.backend() as (client, _):
            listing = await self.request(client, "GET", "/account-folders", base="/api")
            self.assertEqual((listing["total"], listing["unfiled"]), (4, 3))
            self.assertEqual([item["name"] for item in listing["folders"]], ["Польща"])
            async with self.sessions() as db:
                self.assertEqual(await db.scalar(select(func.count()).select_from(TelegramAccount)), 4)
                self.assertEqual(await db.scalar(select(func.count()).select_from(TelegramAccountChat)), chats_before)
                self.assertEqual(await db.scalar(select(func.count()).select_from(TelegramAccountFolderMember)), 1)
        self.sender.assert_not_awaited()

    async def test_journal_groups_by_account_in_numeric_order(self):
        async with self.backend() as (client, _):
            await self.seed(client, accounts=3)
            async with self.sessions() as db:
                for account_id, name in ((1, "Chat-10"), (2, "Chat-2"), (3, "Chat-1")):
                    await db.execute(update(TelegramAccount).where(TelegramAccount.id == account_id).values(name=name))
                await db.commit()
            await self.add_chat(client, SECOND, "second_group", accounts=(1, 2, 3))
            profile = await self.profile(client, account_ids=[1, 2, 3], chat_ids=[CHAT, SECOND], enabled=True)
            simulated = await self.request(client, "POST", f"/profiles/{profile['id']}/simulate")
            self.assertTrue(simulated["eligible"], simulated)
            run = await self.start(client, profile)
            journal = await self.request(client, "GET", f"/runs/{run['id']}/journal")
            names = [item["name"] for item in journal]
            self.assertEqual(names, sorted(names, key=lambda name: int(name.split("-")[1])))
            row = next(row for item in journal for row in item["rows"] if row["chat_id"] == SECOND)
            self.assertEqual(row["group_link"], "https://t.me/second_group")
            self.assertEqual(sum(item["groups"] for item in journal), 2)
            self.assertTrue(all(item["queued"] == len(item["rows"]) for item in journal))
            await self.request(client, "GET", "/runs/999/journal", 404)
        self.sender.assert_not_awaited()


del MailingGroupsAPITests, Fixtures


if __name__ == "__main__":
    unittest.main()

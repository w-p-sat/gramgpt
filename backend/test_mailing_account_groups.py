import unittest

from sqlalchemy import func, select

from mailing_models import MailingSourceApproval
from models import TelegramAccountChat, TelegramChat, TelegramChatSyncState, TelegramChatTopic
from test_mailing_api import CHAT, MailingAPITests
from test_mailing_approvals import ADS, EXCLUDED, NEW, REJECTED, MailingBulkApprovalTests

Fixtures = type("Fixtures", (MailingBulkApprovalTests,), {
    name: None for base in (MailingAPITests, MailingBulkApprovalTests) for name in dir(base) if name.startswith("test_")})
del MailingBulkApprovalTests, MailingAPITests


class MailingAccountGroupTests(Fixtures):
    async def test_groups_by_accounts_reports_rights_approval_and_topics_without_changes(self):
        async with self.backend() as (client, _):
            await self.seed(client)
            await self.add_groups()
            now = self.aware_now().replace(tzinfo=None)
            async with self.sessions() as db:
                db.add(TelegramChat(telegram_chat_id=-30009, title="Форум", chat_type="supergroup", forum=True, observed_at=now))
                db.add(TelegramChat(telegram_chat_id=-30010, title="Вийшли", chat_type="group", observed_at=now))
                await db.flush()
                db.add(TelegramAccountChat(account_id=1, telegram_chat_id=-30009, active=True, last_seen_at=now,
                                           rights={"can_read": True, "can_send_text": False}))
                db.add(TelegramAccountChat(account_id=1, telegram_chat_id=-30010, active=False, last_seen_at=now, rights={}))
                db.add(TelegramChatTopic(chat_id=-30009, topic_id=4, title="Вакансії", observed_at=now))
                db.add(TelegramChatSyncState(account_id=1, started_at=now, last_synced_at=now))
                approvals = await db.scalar(select(func.count()).select_from(MailingSourceApproval))
                await db.commit()
            result = await self.request(client, "POST", "/sources/by-accounts",
                                        json={"account_ids": [1, 2], "chat_ids": [-30010]})
            first, second = result["accounts"]
            self.assertEqual({row["chat_id"] for row in first["groups"]}, {CHAT, -30009}, "лише чинне членство")
            self.assertTrue(first["synced_at"].endswith("Z"))
            self.assertIsNone(second["synced_at"])
            rights = {row["chat_id"]: row["rights"] for row in first["groups"]}
            self.assertEqual(rights[-30009], ["read"])
            self.assertIn("text", rights[CHAT])
            groups = {row["chat_id"]: row for row in result["groups"]}
            self.assertEqual({chat: groups[chat]["approval"] for chat in (CHAT, NEW, EXCLUDED, REJECTED, ADS)}, {
                CHAT: "approved", NEW: "pending", EXCLUDED: "source_excluded", REJECTED: "source_rejected",
                ADS: "ads_forbidden"})
            self.assertEqual(groups[-30009]["topic"]["state"], "source_not_approved")
            self.assertIn(-30010, groups, "група кампанії без членства теж повертається")
            counts = await self.request(client, "GET", "/accounts/group-counts")
            self.assertEqual((counts["1"]["groups"], counts["2"]["groups"]), (2, 5))
            await self.request(client, "POST", "/sources/by-accounts", 422, json={"account_ids": [0]})
            async with self.sessions() as db:
                self.assertEqual(await db.scalar(select(func.count()).select_from(MailingSourceApproval)), approvals)


if __name__ == "__main__":
    unittest.main()

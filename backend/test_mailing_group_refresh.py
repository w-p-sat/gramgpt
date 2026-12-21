import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select, update

from models import TelegramAccount, TelegramAccountChat, TelegramChat, TelegramChatSyncState
from telegram_service import DialogSyncError
from test_mailing_account_state import Fixtures as BaseFixtures
from test_mailing_api import CHAT

Fixtures = BaseFixtures
del BaseFixtures
NEW = -777


class MailingGroupRefreshTests(Fixtures):
    async def test_each_account_is_refreshed_alone_without_touching_campaigns(self):
        async with self.backend() as (client, _):
            await self.seed(client, accounts=3)
            profile = await self.profile(client, account_ids=[1, 2])
            now = self.aware_now().replace(tzinfo=None)

            async def read(db, account):
                # Підмінне читання діалогів: акаунт 1 бачить нову групу, акаунт 2 отримує FloodWait.
                if account.id == 2:
                    raise DialogSyncError("rate_limit", 30, scope="account")
                db.add(TelegramChat(telegram_chat_id=NEW, title="Нова група", chat_type="supergroup", observed_at=now))
                await db.flush()
                db.add(TelegramAccountChat(account_id=1, telegram_chat_id=NEW, active=True, rights={"can_read": True},
                                           last_seen_at=now))
                db.add(TelegramChatSyncState(account_id=1, started_at=now, last_synced_at=now))
                await db.commit()
                return SimpleNamespace(chats=[CHAT, NEW])

            async with self.sessions() as db:
                await db.execute(update(TelegramAccount).where(TelegramAccount.id == 3).values(enabled=False))
                await db.commit()
            with patch("mailing_preparation.sync_account_chats", AsyncMock(side_effect=read)) as sync:
                first = await self.request(client, "POST", "/accounts/1/groups/sync")
                second = await self.request(client, "POST", "/accounts/2/groups/sync")
                third = await self.request(client, "POST", "/accounts/3/groups/sync")
                await self.request(client, "POST", "/accounts/99/groups/sync", 404)
            self.assertEqual((first["synced"], first["groups"], first["chats"]), (True, 2, 2))
            self.assertIsNotNone(first["synced_at"])
            self.assertEqual((second["synced"], second["reason"], second["groups"]), (False, "flood_wait", 1),
                             "помилка одного акаунта не стирає його збережений список")
            self.assertEqual((third["synced"], third["reason"]), (False, "disabled"))
            self.assertEqual(sync.await_count, 2, "вимкнений акаунт не звертається до Telegram")
            stored = await self.request(client, "GET", f"/profiles/{profile['id']}")
            self.assertEqual(stored["chat_ids"], [CHAT], "вибрані групи кампанії не змінюються")
            counts = await self.request(client, "GET", "/accounts/group-counts")
            self.assertEqual((counts["1"]["groups"], counts["2"]["groups"]), (2, 1))
            async with self.sessions() as db:
                self.assertTrue(await db.scalar(select(TelegramAccountChat.active).where(
                    TelegramAccountChat.account_id == 1, TelegramAccountChat.telegram_chat_id == NEW)))


if __name__ == "__main__":
    unittest.main()

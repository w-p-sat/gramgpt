import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from parser_dispatch import claim, finish, register
from parser_search_bot import BotProtocolError, prepare_dialog
from parser_web_api import statistics_since


class DispatchTests(unittest.TestCase):
    def test_statistics_periods_use_kyiv_midnight_and_rolling_time(self):
        instant = datetime(2026, 12, 3, 0, 30, tzinfo=timezone.utc)
        with patch("parser_web_api.now", return_value=instant):
            self.assertEqual(statistics_since("today"), datetime(2026, 12, 2, 22, tzinfo=timezone.utc))
            self.assertEqual(statistics_since("24h"), datetime(2026, 12, 2, 0, 30, tzinfo=timezone.utc))
            self.assertIsNone(statistics_since("all"))

    def test_expired_lease_is_reclaimed_and_old_owner_cannot_finish(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "dispatch.db"
            for kind in ("web_search", "catalog_scan", "telegram_dispatch"):
                register(path, kind)
            with patch("parser_dispatch.time", return_value=1000):
                self.assertTrue(claim(path, "catalog_scan", "old"))
                self.assertFalse(claim(path, "catalog_scan", "new"))
                self.assertTrue(claim(path, "web_search", "web"))
            with patch("parser_dispatch.time", return_value=1121):
                self.assertTrue(claim(path, "catalog_scan", "new"))
                finish(path, "catalog_scan", "old", "completed")
                self.assertFalse(claim(path, "catalog_scan", "other"))
                finish(path, "catalog_scan", "new", "completed")
            with closing(sqlite3.connect(path)) as db:
                row = db.execute("SELECT due_at, owner, last_result FROM parser_dispatch WHERE kind='catalog_scan'").fetchone()
                self.assertEqual(row, (1131, None, "completed"))
            # Verification dispatch re-reads the whole web queue, so it runs less often.
            with patch("parser_dispatch.time", return_value=2000):
                self.assertTrue(claim(path, "telegram_dispatch", "verify"))
                finish(path, "telegram_dispatch", "verify", "completed")
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT due_at FROM parser_dispatch WHERE kind='telegram_dispatch'").fetchone(),
                                 (2030,))


class BotPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def test_initialization_requires_permission_and_does_not_repeat_uncertain_send(self):
        client = AsyncMock()
        client.get_messages.return_value = []
        can_continue, save = AsyncMock(return_value=True), AsyncMock()
        with self.assertRaisesRegex(BotProtocolError, "bot_initialization_permission_required"):
            await prepare_dialog(client, "peer", {}, save, can_continue, permitted=False)
        client.send_message.assert_not_awaited()
        with patch("parser_search_bot.ACTION_DELAY", 0):
            with self.assertRaisesRegex(BotProtocolError, "bot_start_pending"):
                await prepare_dialog(client, "peer", {}, save, can_continue, permitted=True)
        save.assert_awaited_once_with({"start_reserved": True})
        with self.assertRaisesRegex(BotProtocolError, "bot_start_unconfirmed"):
            await prepare_dialog(client, "peer", {"start_reserved": True}, save, can_continue, permitted=True)
        client.get_messages.return_value = [SimpleNamespace(out=False, buttons=[], raw_text="Enter a query")]
        await prepare_dialog(client, "peer", {"start_reserved": True}, save, can_continue, permitted=True)
        self.assertEqual(save.await_args.args, ({"ready": True},))
        client.get_messages.return_value = [SimpleNamespace(out=False, buttons=[], raw_text="Rate limit")]
        with self.assertRaisesRegex(BotProtocolError, "service_limit"):
            await prepare_dialog(client, "peer", {"ready": True}, save, can_continue, permitted=True)
        client.send_message.assert_awaited_once_with("peer", "/start", parse_mode=None)

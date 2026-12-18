"""Адаптер «Повідомлень» на справжніх типах Telethon без мережі: нормалізація, фільтр діалогів, помилки."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from telethon import errors
from telethon.tl.types import (
    Channel, ChatPhotoEmpty, Dialog, Message, MessageEntityTextUrl, MessageEntityUrl, MessageFwdHeader,
    MessageReactions, MessageReplyHeader, MessageService, MessageActionSetMessagesTTL, PeerNotifySettings, PeerUser,
    ReactionCount, ReactionEmoji, User, UserStatusOnline,
)

import messenger_telegram as adapter
from telegram_service import DialogSyncError

NOW = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)


def user(user_id, first, *, is_self=False, bot=False, username=None):
    return User(id=user_id, first_name=first, last_name=None, username=username, is_self=is_self, bot=bot,
                access_hash=1, status=UserStatusOnline(expires=NOW + timedelta(minutes=5)))


def text_message(message_id, text, *, out=False, **extra):
    return Message(id=message_id, peer_id=PeerUser(5), date=NOW, message=text, out=out, **extra)


class FakeDialog(SimpleNamespace):
    pass


class FakeClient:
    instances = []
    fail = None

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.sent = []
        self.requests = []
        FakeClient.instances.append(self)

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return user(1, "Я", is_self=True, username="me_account")

    async def get_dialogs(self, limit=100, folder=0):
        settings = PeerNotifySettings(mute_until=NOW + timedelta(days=1))
        raw = Dialog(peer=PeerUser(5), top_message=3, read_inbox_max_id=2, read_outbox_max_id=3, unread_count=1,
                     unread_mentions_count=0, unread_reactions_count=0, unread_poll_votes_count=0, notify_settings=settings, unread_mark=True)
        rows = [
            FakeDialog(entity=user(5, "Олена", username="olena"), dialog=raw, unread_count=1, pinned=True,
                       message=text_message(3, "Привіт")),
            FakeDialog(entity=user(1, "Я", is_self=True), dialog=raw, unread_count=0, pinned=False, message=None),
            FakeDialog(entity=Channel(id=9, title="Канал", photo=ChatPhotoEmpty(), date=NOW), dialog=raw,
                       unread_count=0, pinned=False, message=None),
        ]
        return rows if folder == 0 else []

    async def get_input_entity(self, peer_id):
        if peer_id == 404:
            raise ValueError("unknown")
        return PeerUser(peer_id)

    async def get_messages(self, peer, limit=50, min_id=0, max_id=0, ids=None):
        return [text_message(4, "новіше"), text_message(3, "старіше")]

    async def send_message(self, peer, text, reply_to=None, link_preview=True):
        if FakeClient.fail:
            raise FakeClient.fail
        self.sent.append((peer, text, reply_to))
        return text_message(10, text, out=True, reply_to=MessageReplyHeader(reply_to_msg_id=reply_to) if reply_to else None)

    async def __call__(self, request):
        self.requests.append(request)

    # Справжня реалізація Telethon: перевіряється, який запит іде в Telegram.
    from telethon import TelegramClient as _Real
    send_read_acknowledge = _Real.send_read_acknowledge
    del _Real


class Normalization(unittest.TestCase):
    def test_links_reactions_forward_reply(self):
        message = text_message(
            7, "див. example.com і тут", out=True,
            entities=[MessageEntityUrl(offset=5, length=11), MessageEntityTextUrl(offset=19, length=3, url="https://t.me/x")],
            reactions=MessageReactions(results=[ReactionCount(reaction=ReactionEmoji("👍"), count=2, chosen_order=1)]),
            fwd_from=MessageFwdHeader(date=NOW, from_name="Іван"), reply_to=MessageReplyHeader(reply_to_msg_id=3))
        row = adapter.normalize(message)
        self.assertEqual(row["links"], ["https://example.com", "https://t.me/x"])
        self.assertEqual(row["reactions"], [{"emoji": "👍", "count": 2, "chosen": True}])
        self.assertEqual((row["forward_from"], row["reply_to_id"], row["out"]), ("Іван", 3, True))
        self.assertEqual(row["date"], NOW.replace(tzinfo=None))
        self.assertIsNone(row["media_kind"])

    def test_service_message(self):
        service = MessageService(id=8, peer_id=PeerUser(5), date=NOW, action=MessageActionSetMessagesTTL(period=86400))
        row = adapter.normalize(service)
        self.assertEqual((row["media_kind"], row["text"]), ("service", "Змінено таймер автовидалення"))


class AdapterCalls(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeClient.instances, FakeClient.fail = [], None
        self.enterContext(patch("telegram_service.TelegramClient", FakeClient))

    async def test_read_dialogs_only_private_users_and_flags(self):
        result = await adapter.read_dialogs("380000000001")
        self.assertEqual([row["peer_id"] for row in result["dialogs"]], [5], "лише особисті діалоги, без себе й каналів")
        row = result["dialogs"][0]
        self.assertEqual((row["username"], row["pinned"], row["muted"], row["unread_mark"], row["peer_status"]),
                         ("olena", True, True, True, "online"))
        self.assertEqual(row["top"]["text"], "Привіт")
        self.assertEqual(result["me"]["username"], "me_account")
        self.assertFalse(FakeClient.instances[0].kwargs["receive_updates"], "без власного потоку оновлень")

    async def test_history_sorted_and_send(self):
        rows = await adapter.read_history("380000000001", 5, min_id=2)
        self.assertEqual([row["telegram_id"] for row in rows], [3, 4])
        sent = await adapter.send_text("380000000001", 5, "Відповідь", reply_to=3)
        self.assertEqual((sent["telegram_id"], sent["out"], sent["reply_to_id"]), (10, True, 3))
        with self.assertRaises(adapter.MessengerRejected) as missing:
            await adapter.send_text("380000000001", 404, "x")
        self.assertEqual(missing.exception.reason, "peer_not_found")

    async def test_send_errors_are_not_retried(self):
        FakeClient.fail = errors.FloodWaitError(request=None, capture=42)
        with self.assertRaises(DialogSyncError) as flood:
            await adapter.send_text("380000000001", 5, "x")
        self.assertEqual((flood.exception.category, flood.exception.retry_after), ("rate_limit", 42))
        FakeClient.fail = errors.PeerFloodError(request=None)
        with self.assertRaises(adapter.MessengerRejected) as peer_flood:
            await adapter.send_text("380000000001", 5, "x")
        self.assertEqual(peer_flood.exception.reason, "peer_flood")

    async def test_dialog_flags_use_telegram_requests(self):
        for flag in ("unread", "pinned", "archived", "muted"):
            await adapter.set_dialog_flag("380000000001", 5, flag, True)
        names = [type(request).__name__ for client in FakeClient.instances for request in client.requests]
        self.assertEqual(names, ["MarkDialogUnreadRequest", "ToggleDialogPinRequest", "EditPeerFoldersRequest",
                                 "UpdateNotifySettingsRequest"])


class Reading(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeClient.instances = []
        self.enterContext(patch("telegram_service.TelegramClient", FakeClient))

    async def test_mark_read_sends_read_history_and_clears_unread_mark(self):
        await adapter.mark_read("380000000001", 5, 7)
        await adapter.mark_read("380000000001", 5, 9, clear_mark=True)
        requests = [request for client in FakeClient.instances for request in client.requests]
        self.assertEqual([(type(request).__name__, getattr(request, "max_id", None)) for request in requests],
                         [("ReadHistoryRequest", 7), ("ReadHistoryRequest", 9), ("MarkDialogUnreadRequest", None)])
        self.assertFalse(requests[-1].unread)


if __name__ == "__main__":
    unittest.main()


class ListenClient:
    """Підмінний постійний клієнт: обробники подій реєструються, а «з'єднання» закривається тестом."""
    last = None

    def __init__(self, session, *args, **kwargs):
        self.session, self.kwargs, self.handlers = session, kwargs, []
        self.closed = None
        ListenClient.last = self

    async def connect(self):
        import asyncio
        self.closed = asyncio.get_running_loop().create_future()

    async def disconnect(self):
        if self.closed is not None and not self.closed.done():
            self.closed.set_result(None)

    async def is_user_authorized(self):
        return True

    async def get_me(self, input_peer=False):
        from telethon.tl.types import InputPeerUser
        return InputPeerUser(user_id=1, access_hash=0)

    def add_event_handler(self, callback, event):
        self.handlers.append((callback, event))

    @property
    def disconnected(self):
        return self.closed


class Listening(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import sqlite3
        import tempfile
        from contextlib import closing
        from pathlib import Path
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("messenger_telegram.get_session_path", lambda phone: self.directory / phone))
        with closing(sqlite3.connect(self.directory / "380001.session")) as db, db:
            db.execute("CREATE TABLE sessions (dc_id INTEGER, server_address TEXT, port INTEGER, auth_key BLOB, takeout_id INTEGER)")
            db.execute("INSERT INTO sessions VALUES (2, '149.154.167.51', 443, ?, NULL)", (bytes(range(256)),))
        self.enterContext(patch("telegram_service.TelegramClient", ListenClient))

    async def test_missing_session_is_unauthorized_and_not_created(self):
        with self.assertRaises(DialogSyncError) as caught:
            await adapter.listen("380002", None, None)
        self.assertEqual(caught.exception.category, "unauthorized")
        self.assertFalse((self.directory / "380002.session").exists(), "файл сесії не створюється")

    async def test_events_from_in_memory_copy_of_session(self):
        import asyncio
        from telethon.sessions import MemorySession
        from telethon.tl.types import UpdateReadHistoryInbox, UpdateReadHistoryOutbox, UpdateDialogUnreadMark, DialogPeer
        received, ready = [], asyncio.Event()

        async def on_event(event):
            received.append(event)

        async def on_ready():
            ready.set()

        task = asyncio.create_task(adapter.listen("380001", on_event, on_ready))
        await ready.wait()
        client = ListenClient.last
        self.assertIsInstance(client.session, MemorySession, "постійний клієнт не відкриває файл сесії")
        self.assertEqual((client.session.dc_id, client.session.port), (2, 443))
        self.assertTrue(client.kwargs["receive_updates"])
        self.assertEqual(client.kwargs["flood_sleep_threshold"], 0)
        new_message, edited, raw = (handler for handler, _ in client.handlers)

        def event(chat_id, chat, message, private=True):
            return SimpleNamespace(is_private=private, chat_id=chat_id, chat=chat, message=message)

        await new_message(event(5, user(5, "Олена", username="olena"), text_message(7, "Нове вхідне")))
        await new_message(event(5, None, text_message(8, "Надіслано з телефона", out=True)))
        await new_message(event(1, user(1, "Я", is_self=True), text_message(9, "Збережене")))
        await new_message(event(-100, None, text_message(10, "Група"), private=False))
        await edited(event(5, None, text_message(7, "Нове вхідне (змінено)")))
        await raw(UpdateReadHistoryInbox(peer=PeerUser(5), max_id=7, still_unread_count=0, pts=1, pts_count=1))
        await raw(UpdateReadHistoryOutbox(peer=PeerUser(5), max_id=8, pts=2, pts_count=1))
        await raw(UpdateDialogUnreadMark(peer=DialogPeer(peer=PeerUser(5)), unread=True))
        self.assertEqual([row["type"] for row in received], ["message", "message", "edit", "read_inbox", "read_outbox", "unread_mark"])
        self.assertEqual((received[0]["peer_id"], received[0]["message"]["text"], received[0]["user"]["username"]), (5, "Нове вхідне", "olena"))
        self.assertTrue(received[1]["message"]["out"] and received[1]["user"] is None)
        self.assertEqual(received[3]["still_unread"], 0)
        await client.disconnect()
        await task  # втрата з'єднання завершує listen, а приймач підключається знову

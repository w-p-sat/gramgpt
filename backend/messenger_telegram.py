"""Telegram-адаптер модуля «Повідомлення» для особистих діалогів підключених акаунтів.

Наявна сесія акаунта використовується так само, як в інших модулях GramGPT: на кожну операцію відкривається
короткий клієнт без власного потоку оновлень (``receive_updates=False``). Повторної авторизації немає.
Операції однієї сесії серіалізуються спільним блокуванням ``telegram_service``, тож модулі не відкривають
файл сесії одночасно.

- Читання проходять через ``guarded_telegram_read``: FloodWait стає паузою акаунта (``DialogSyncError``).
- Зміни проходять через ``serialized_telegram_session``. FloodWait не обходиться повтором, а повертається
  викликачу як ``rate_limit``.
- Виняток — ``listen`` для фонового отримання нових повідомлень: один постійний клієнт на акаунт із
  ``receive_updates=True`` на ``MemorySession``. Ключ авторизації один раз читається з файлу сесії лише для
  читання, тож файл не тримається відкритим і не змінюється, а інші модулі працюють із ним як і раніше.

Клієнт створюється через ``telegram_service.TelegramClient``, тож тестова підміна блокує мережу й тут.
"""
import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from telethon import errors, events
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession
from telethon.tl.functions.account import UpdateNotifySettingsRequest
from telethon.tl.functions.folders import EditPeerFoldersRequest
from telethon.tl.functions.messages import MarkDialogUnreadRequest, ToggleDialogPinRequest
from telethon.tl.types import (
    InputDialogPeer, InputFolderPeer, InputNotifyPeer, InputPeerNotifySettings, MessageEntityTextUrl,
    MessageEntityUrl, MessageMediaWebPage, MessageService, PeerUser, ReactionEmoji, UpdateDialogUnreadMark,
    UpdateReadHistoryInbox, UpdateReadHistoryOutbox, User, UserStatusLastMonth,
    UserStatusLastWeek, UserStatusOffline, UserStatusOnline, UserStatusRecently, WebPage,
)
from telethon.utils import get_display_name

import telegram_service
from config import TELEGRAM_API_HASH, TELEGRAM_API_ID
from telegram_service import DialogSyncError, get_session_path, guarded_telegram_read, public_username, \
    serialized_telegram_session

DIALOGS_LIMIT = 100
ARCHIVE_LIMIT = 50
AVATARS_PER_SYNC = 25
MAX_DOWNLOAD = 50 * 1024 * 1024
MUTE_FOREVER = 2 ** 31 - 1


class MessengerRejected(ValueError):
    """Telegram відхилив дію. reason — службовий код без вмісту повідомлення."""

    def __init__(self, reason, retry_after=None):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


def _client(phone):
    return telegram_service.TelegramClient(str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
                                           receive_updates=False, flood_sleep_threshold=0, request_retries=1)


async def _connect(client):
    await client.connect()
    if not await client.is_user_authorized():
        raise DialogSyncError("unauthorized")


def _rejections(operation):
    """Помилки Telegram під час зміни перетворюються на службові коди. FloodWait стає rate_limit акаунта."""
    @wraps(operation)
    async def run(*args, **kwargs):
        try:
            return await operation(*args, **kwargs)
        except errors.FloodWaitError as error:
            raise DialogSyncError("rate_limit", max(1, error.seconds), scope="account") from None
        except errors.PeerFloodError:
            raise MessengerRejected("peer_flood") from None
        except (errors.UserIsBlockedError, errors.YouBlockedUserError, errors.InputUserDeactivatedError):
            raise MessengerRejected("blocked") from None
        except (errors.UserPrivacyRestrictedError, errors.PremiumAccountRequiredError, errors.ChatWriteForbiddenError):
            raise MessengerRejected("privacy") from None
        except errors.MessageTooLongError:
            raise MessengerRejected("too_long") from None
        except (errors.MessageEmptyError,):
            raise MessengerRejected("empty") from None
        except (errors.MediaInvalidError, errors.FilePartsInvalidError, errors.PhotoInvalidDimensionsError,
                errors.PhotoExtInvalidError):
            raise MessengerRejected("media_invalid") from None
        except (errors.UnauthorizedError, errors.AuthKeyUnregisteredError, errors.SessionRevokedError):
            raise DialogSyncError("unauthorized") from None
        except (ConnectionError, OSError, TimeoutError):
            raise MessengerRejected("network") from None
    return run


def naive(value):
    if value is None:
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def peer_status(user):
    status = getattr(user, "status", None)
    if isinstance(status, UserStatusOnline):
        return "online"
    if isinstance(status, UserStatusOffline):
        return "offline:" + naive(status.was_online).isoformat()
    if isinstance(status, UserStatusRecently):
        return "recently"
    if isinstance(status, UserStatusLastWeek):
        return "last_week"
    if isinstance(status, UserStatusLastMonth):
        return "last_month"
    return None


def photo_key(user):
    photo = getattr(user, "photo", None)
    return str(photo.photo_id) if getattr(photo, "photo_id", None) else None


SERVICE_TEXT = {
    "MessageActionSetMessagesTTL": "Змінено таймер автовидалення",
    "MessageActionPhoneCall": "Дзвінок",
    "MessageActionContactSignUp": "Користувач приєднався до Telegram",
    "MessageActionScreenshotTaken": "Зроблено знімок екрана",
    "MessageActionPinMessage": "Закріплено повідомлення",
    "MessageActionHistoryClear": "Історію очищено",
}


def _media(message):
    """Тип і метадані вкладення без завантаження файлу."""
    file = message.file
    meta = {}
    if file is not None:
        meta = {key: value for key, value in {
            "name": file.name, "size": file.size, "mime": file.mime_type, "duration": file.duration,
            "width": file.width, "height": file.height, "title": file.title, "performer": file.performer,
            "emoji": file.emoji,
        }.items() if value not in (None, "")}
    if message.photo:
        return "photo", meta
    if message.sticker:
        mime = meta.get("mime", "")
        return "sticker", {**meta, "animated": mime in ("application/x-tgsticker", "video/webm")}
    if message.voice:
        return "voice", meta
    if message.video_note:
        return "round", meta
    if message.gif:
        return "video", {**meta, "gif": True}
    if message.video:
        return "video", meta
    if message.audio:
        return "audio", meta
    if message.document:
        return "document", meta
    media = message.media
    if isinstance(media, MessageMediaWebPage) and isinstance(media.webpage, WebPage):
        page = media.webpage
        return "link", {"url": page.url, "site": page.site_name, "title": page.title,
                        "description": (page.description or "")[:300]}
    if media is not None:
        return "other", {"type": type(media).__name__}
    return None, None


def _links(message):
    links = []
    try:
        pairs = message.get_entities_text() or []
    except Exception:  # noqa: BLE001 — некоректні зсуви сутностей не мають ламати синхронізацію
        pairs = []
    for entity, text in pairs:
        if isinstance(entity, MessageEntityTextUrl):
            links.append(entity.url)
        elif isinstance(entity, MessageEntityUrl):
            links.append(text if "://" in text else "https://" + text)
    media = message.media
    if isinstance(media, MessageMediaWebPage) and isinstance(media.webpage, WebPage) and media.webpage.url:
        links.append(media.webpage.url)
    return list(dict.fromkeys(links))[:20] or None


def _reactions(message):
    results = getattr(getattr(message, "reactions", None), "results", None) or []
    rows = []
    for row in results:
        reaction = row.reaction
        emoji = reaction.emoticon if isinstance(reaction, ReactionEmoji) else "★"
        rows.append({"emoji": emoji, "count": row.count, "chosen": row.chosen_order is not None})
    return rows or None


def _forward(message):
    forward = message.fwd_from
    if forward is None:
        return None
    sender = getattr(message.forward, "sender", None) or getattr(message.forward, "chat", None)
    return (get_display_name(sender) if sender else None) or forward.from_name or "Переслане повідомлення"


def normalize(message):
    """Повідомлення Telethon як словник для локальної бази."""
    if isinstance(message, MessageService):
        name = type(message.action).__name__
        return {"telegram_id": message.id, "date": naive(message.date), "edit_date": None, "out": bool(message.out),
                "text": SERVICE_TEXT.get(name, "Службова подія"), "reply_to_id": None, "forward_from": None,
                "media_kind": "service", "media": {"action": name}, "links": None, "reactions": None}
    kind, meta = _media(message)
    reply = getattr(message, "reply_to", None)
    return {
        "telegram_id": message.id, "date": naive(message.date), "edit_date": naive(message.edit_date),
        "out": bool(message.out), "text": message.message or "",
        "reply_to_id": getattr(reply, "reply_to_msg_id", None), "forward_from": _forward(message),
        "media_kind": kind, "media": meta, "links": _links(message), "reactions": _reactions(message),
    }


def _dialog_row(dialog, archived, now):
    user = dialog.entity
    settings = getattr(dialog.dialog, "notify_settings", None)
    mute_until = getattr(settings, "mute_until", None)
    muted = bool(mute_until and naive(mute_until) > now)
    top = dialog.message
    return {
        "peer_id": user.id, "title": get_display_name(user) or (user.username or str(user.id)),
        "first_name": user.first_name, "last_name": user.last_name, "username": public_username(user),
        "phone": user.phone, "is_bot": bool(user.bot), "peer_status": peer_status(user), "photo_id": photo_key(user),
        "unread_count": dialog.unread_count or 0, "unread_mark": bool(getattr(dialog.dialog, "unread_mark", False)),
        "read_inbox_max_id": getattr(dialog.dialog, "read_inbox_max_id", 0) or 0,
        "read_outbox_max_id": getattr(dialog.dialog, "read_outbox_max_id", 0) or 0,
        "pinned": bool(dialog.pinned), "archived": archived, "muted": muted,
        "top": normalize(top) if top is not None else None,
    }


@guarded_telegram_read
async def read_dialogs(phone: str, *, avatar_dir: str | None = None, known_photos: dict | None = None,
                       own_photo: str | None = None) -> dict:
    """Особисті діалоги акаунта (основний список і архів) з верхнім повідомленням кожного.

    Маленькі аватари завантажуються лише для змінених фото, не більше AVATARS_PER_SYNC за прохід."""
    known_photos = known_photos or {}
    client = _client(phone)
    try:
        await _connect(client)
        now = naive(datetime.now(timezone.utc))
        me = await client.get_me()
        rows = []
        for folder, limit in ((0, DIALOGS_LIMIT), (1, ARCHIVE_LIMIT)):
            for dialog in await client.get_dialogs(limit=limit, folder=folder):
                if isinstance(dialog.entity, User) and not dialog.entity.is_self:
                    rows.append(_dialog_row(dialog, folder == 1, now))
        avatars, own = {}, None
        if avatar_dir:
            directory = Path(avatar_dir)
            directory.mkdir(parents=True, exist_ok=True)
            budget = AVATARS_PER_SYNC
            entities = {dialog_row["peer_id"]: dialog_row for dialog_row in rows}
            if photo_key(me) and photo_key(me) != own_photo:
                name = f"self-{me.id}-{photo_key(me)}.jpg"
                if await client.download_profile_photo("me", file=str(directory / name), download_big=False):
                    own = name
                    budget -= 1
            for peer_id, row in entities.items():
                if budget <= 0:
                    break
                if row["photo_id"] and row["photo_id"] != known_photos.get(peer_id):
                    name = f"{peer_id}-{row['photo_id']}.jpg"
                    if await client.download_profile_photo(peer_id, file=str(directory / name), download_big=False):
                        avatars[peer_id] = name
                    budget -= 1
        return {"me": {"user_id": me.id, "username": public_username(me), "name": get_display_name(me),
                       "photo_id": photo_key(me), "avatar_file": own},
                "dialogs": rows, "avatars": avatars}
    finally:
        await client.disconnect()


async def _peer(client, peer_id):
    try:
        return await client.get_input_entity(peer_id)
    except ValueError:
        # Сесія ще не бачила цього користувача: один прохід діалогів заповнює кеш сутностей.
        await client.get_dialogs(limit=DIALOGS_LIMIT)
        try:
            return await client.get_input_entity(peer_id)
        except ValueError:
            raise MessengerRejected("peer_not_found") from None


@guarded_telegram_read
async def read_history(phone: str, peer_id: int, *, min_id: int = 0, max_id: int = 0, limit: int = 50) -> list[dict]:
    """Сторінка історії: новіші за min_id або старіші за max_id. Повертається від старих до нових."""
    client = _client(phone)
    try:
        await _connect(client)
        peer = await _peer(client, peer_id)
        messages = await client.get_messages(peer, limit=limit, min_id=min_id, max_id=max_id)
        return sorted((normalize(message) for message in messages if message is not None),
                      key=lambda row: row["telegram_id"])
    finally:
        await client.disconnect()


@serialized_telegram_session
@_rejections
async def send_text(phone: str, peer_id: int, text: str, *, reply_to: int | None = None) -> dict:
    client = _client(phone)
    try:
        await _connect(client)
        peer = await _peer(client, peer_id)
        return normalize(await client.send_message(peer, text, reply_to=reply_to, link_preview=True))
    finally:
        await client.disconnect()


@serialized_telegram_session
@_rejections
async def send_file(phone: str, peer_id: int, path: str, *, kind: str, caption: str = "", file_name: str | None = None,
                    reply_to: int | None = None) -> dict:
    client = _client(phone)
    try:
        await _connect(client)
        peer = await _peer(client, peer_id)
        from telethon.tl.types import DocumentAttributeFilename
        attributes = [DocumentAttributeFilename(file_name)] if file_name and kind in ("document", "audio") else None
        message = await client.send_file(
            peer, path, caption=caption or None, reply_to=reply_to, force_document=kind == "document",
            voice_note=kind == "voice", supports_streaming=kind == "video", attributes=attributes)
        return normalize(message)
    finally:
        await client.disconnect()


@serialized_telegram_session
@_rejections
async def mark_read(phone: str, peer_id: int, max_id: int = 0, *, clear_mark: bool = False) -> None:
    """messages.readHistory до max_id; clear_mark — також знімає позначку «непрочитаний» діалогу."""
    client = _client(phone)
    try:
        await _connect(client)
        peer = await _peer(client, peer_id)
        await client.send_read_acknowledge(peer, max_id=max_id or None, clear_mentions=False)
        if clear_mark:
            await client(MarkDialogUnreadRequest(peer=InputDialogPeer(peer), unread=False))
    finally:
        await client.disconnect()


@serialized_telegram_session
@_rejections
async def set_dialog_flag(phone: str, peer_id: int, flag: str, value: bool) -> None:
    """unread / pinned / archived / muted у Telegram для одного діалогу."""
    client = _client(phone)
    try:
        await _connect(client)
        peer = await _peer(client, peer_id)
        if flag == "unread":
            await client(MarkDialogUnreadRequest(peer=InputDialogPeer(peer), unread=value))
        elif flag == "pinned":
            await client(ToggleDialogPinRequest(peer=InputDialogPeer(peer), pinned=value))
        elif flag == "archived":
            await client(EditPeerFoldersRequest([InputFolderPeer(peer=peer, folder_id=1 if value else 0)]))
        elif flag == "muted":
            await client(UpdateNotifySettingsRequest(peer=InputNotifyPeer(peer), settings=InputPeerNotifySettings(
                mute_until=MUTE_FOREVER if value else 0)))
        else:
            raise ValueError(flag)
    finally:
        await client.disconnect()


@guarded_telegram_read
async def download_media(phone: str, peer_id: int, message_id: int, destination: str, *, thumb: bool = False) -> str | None:
    """Ліниве завантаження вкладення одного повідомлення у кеш. Повертає шлях або None, якщо вкладення немає."""
    client = _client(phone)
    try:
        await _connect(client)
        peer = await _peer(client, peer_id)
        message = await client.get_messages(peer, ids=message_id)
        if message is None or message.media is None:
            return None
        if not thumb and message.file is not None and (message.file.size or 0) > MAX_DOWNLOAD:
            raise MessengerRejected("too_large")
        if thumb:
            return await client.download_media(message, file=destination, thumb=-1)
        return await client.download_media(message, file=destination)
    finally:
        await client.disconnect()


# ---------------------------------------------------------------- отримання в реальному часі

def user_row(user):
    """Дані співрозмовника з сутності User (без верхнього повідомлення й лічильників)."""
    return {"peer_id": user.id, "title": get_display_name(user) or (user.username or str(user.id)),
            "first_name": user.first_name, "last_name": user.last_name, "username": public_username(user),
            "phone": user.phone, "is_bot": bool(user.bot), "peer_status": peer_status(user), "photo_id": photo_key(user)}


def _load_auth(phone):
    """Копія ключа авторизації наявної сесії в пам'яті. Файл відкривається лише для читання й одразу закривається,
    тож постійне з'єднання не тримає файл сесії й не заважає іншим модулям. Нової авторизації не створюється."""
    path = Path(str(get_session_path(phone)) + ".session")
    if not path.is_file():
        raise DialogSyncError("unauthorized")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        row = db.execute("SELECT dc_id, server_address, port, auth_key FROM sessions").fetchone()
    if not row or not row[3]:
        raise DialogSyncError("unauthorized")
    session = MemorySession()
    session.set_dc(row[0], row[1], row[2])
    session.auth_key = AuthKey(data=row[3])
    return session


def _peer_user(peer):
    return peer.user_id if isinstance(peer, PeerUser) else None


async def listen(phone, on_event, on_ready):
    """Постійне з'єднання акаунта для нових повідомлень (вхідних і надісланих з інших пристроїв), змін, прочитання.

    on_event(dict) отримує події особистих діалогів; on_ready() викликається, коли обробники підключено.
    Повертається, коли з'єднання остаточно втрачено (автоматичне перепідключення Telethon не допомогло)."""
    session = await asyncio.to_thread(_load_auth, phone)
    client = telegram_service.TelegramClient(session, TELEGRAM_API_ID, TELEGRAM_API_HASH, receive_updates=True,
                                             catch_up=False, flood_sleep_threshold=0, auto_reconnect=True,
                                             connection_retries=5, retry_delay=5, request_retries=1)
    try:
        await _connect(client)
        me = await client.get_me(input_peer=True)
        own_id = getattr(me, "user_id", None)

        def private_peer(event):
            if not event.is_private or event.chat_id in (None, own_id):
                return None
            chat = event.chat
            if chat is not None and (not isinstance(chat, User) or chat.is_self):
                return None
            return chat

        async def message_event(event, kind):
            chat = private_peer(event)
            if chat is None and (not event.is_private or event.chat_id in (None, own_id)):
                return
            await on_event({"type": kind, "peer_id": event.chat_id, "message": normalize(event.message),
                            "user": user_row(chat) if chat is not None else None})

        async def new_message(event):
            await message_event(event, "message")

        async def edited(event):
            await message_event(event, "edit")

        async def raw(update):
            if isinstance(update, UpdateReadHistoryInbox) and _peer_user(update.peer):
                await on_event({"type": "read_inbox", "peer_id": update.peer.user_id, "max_id": update.max_id,
                                "still_unread": update.still_unread_count})
            elif isinstance(update, UpdateReadHistoryOutbox) and _peer_user(update.peer):
                await on_event({"type": "read_outbox", "peer_id": update.peer.user_id, "max_id": update.max_id})
            elif isinstance(update, UpdateDialogUnreadMark) and _peer_user(getattr(update.peer, "peer", None)):
                await on_event({"type": "unread_mark", "peer_id": update.peer.peer.user_id, "value": bool(update.unread)})

        client.add_event_handler(new_message, events.NewMessage())
        client.add_event_handler(edited, events.MessageEdited())
        client.add_event_handler(raw, events.Raw((UpdateReadHistoryInbox, UpdateReadHistoryOutbox, UpdateDialogUnreadMark)))
        await on_ready()
        await client.disconnected
    except errors.FloodWaitError as error:
        raise DialogSyncError("rate_limit", max(1, error.seconds), scope="account") from None
    except (errors.UnauthorizedError, errors.AuthKeyUnregisteredError, errors.SessionRevokedError):
        raise DialogSyncError("unauthorized") from None
    finally:
        await client.disconnect()

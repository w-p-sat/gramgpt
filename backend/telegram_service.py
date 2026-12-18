
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
from math import ceil
from pathlib import Path
from time import monotonic
from weakref import WeakValueDictionary

from telethon import TelegramClient
from telethon.utils import get_display_name, get_peer_id
from telethon.errors import FloodWaitError, SessionPasswordNeededError, UnauthorizedError
from telethon.tl.types import Channel, Chat, DocumentAttributeSticker, InputStickerSetEmpty, MessageEmpty, User
from telethon.tl.functions.messages import GetDiscussionMessageRequest, GetForumTopicsByIDRequest
from telethon.tl.types import ForumTopic

from config import TELEGRAM_API_ID, TELEGRAM_API_HASH
from mailing_formats import MEDIA_RIGHTS, format_mailing_text
from parser_telegram_load import close_parser_client, parser_client


SESSIONS_DIR = Path(__file__).resolve().parent / "sessions"
SESSIONS_DIR.mkdir(exist_ok=True)

pending_clients = {}
pending_code_hashes = {}


def normalize_phone(phone: str) -> str:
    return "".join(char for char in phone if char.isdigit())


def get_session_path(phone: str):
    return SESSIONS_DIR / normalize_phone(phone)


@dataclass(frozen=True)
class AccountDialog:
    chat_id: int
    title: str
    username: str | None
    chat_type: str
    rights: dict[str, bool | None]


class DialogSyncError(Exception):
    def __init__(self, category: str, retry_after: int | None = None, *, scope=None):
        super().__init__(category)
        self.category = category
        self.retry_after = retry_after
        self.scope = scope


class TelegramReadGate:
    def __init__(self, loop):
        self.loop = loop
        self.capacity = asyncio.Semaphore(8)
        self.sessions = WeakValueDictionary()
        self.cooldowns: dict[str, float] = {}


_read_gate: TelegramReadGate | None = None


def telegram_gate():
    global _read_gate
    loop = asyncio.get_running_loop()
    if _read_gate is None or _read_gate.loop is not loop:
        _read_gate = TelegramReadGate(loop)
    return _read_gate


def serialized_telegram_session(operation):
    @wraps(operation)
    async def run(phone: str, *args, **kwargs):
        gate = telegram_gate()
        lock = gate.sessions.setdefault(normalize_phone(phone), asyncio.Lock())
        async with lock, gate.capacity:
            return await operation(phone, *args, **kwargs)
    return run


def guarded_telegram_read(operation):
    @wraps(operation)
    async def run(phone: str, *args, **kwargs):
        gate = telegram_gate()
        key = normalize_phone(phone)
        lock = gate.sessions.setdefault(key, asyncio.Lock())
        async with lock, gate.capacity:
            retry_after = ceil(gate.cooldowns.get(key, 0) - monotonic())
            if retry_after > 0:
                raise DialogSyncError("rate_limit", retry_after, scope="account")
            gate.cooldowns.pop(key, None)
            try:
                return await operation(phone, *args, **kwargs)
            except (FloodWaitError, DialogSyncError) as error:
                if isinstance(error, DialogSyncError) and error.category != "rate_limit":
                    raise
                if isinstance(error, DialogSyncError) and error.scope != "account":
                    raise
                delay = max(1, (error.retry_after if isinstance(error, DialogSyncError) else error.seconds) or 1)
                now = monotonic()
                gate.cooldowns = {account: until for account, until in gate.cooldowns.items() if until > now}
                gate.cooldowns[key] = now + delay
                raise DialogSyncError("rate_limit", delay, scope="account") from None
    return run


def telegram_read_retry_after(phone: str) -> int:
    if _read_gate is None:
        return 0
    return max(0, ceil(_read_gate.cooldowns.get(normalize_phone(phone), 0) - monotonic()))


class PublicationNotSent(ValueError):
    def __init__(self, message, *, source_reason=None):
        super().__init__(message)
        self.source_reason = source_reason


_publication_upload = asyncio.Lock()


@dataclass(frozen=True)
class InboundInquiryMessage:
    text: str
    received_at: datetime


def account_dialog(entity) -> AccountDialog | None:
    if isinstance(entity, User):
        if entity.is_self or entity.deleted:
            return None
        title = get_display_name(entity) or entity.username or "Telegram user"
        return AccountDialog(get_peer_id(entity), title, entity.username, "private", {
            "can_read": True, "can_send_text": None, "can_post": None,
            "is_admin": None, "is_creator": None,
        })

    if not isinstance(entity, (Chat, Channel)) or entity.left:
        return None
    if isinstance(entity, Chat) and (entity.deactivated or entity.migrated_to):
        return None
    if isinstance(entity, Channel) and entity.min:
        return None

    broadcast = isinstance(entity, Channel) and bool(entity.broadcast)
    chat_type = "channel" if broadcast else "supergroup" if isinstance(entity, Channel) else "group"
    administrator = entity.admin_rights
    creator = bool(entity.creator)
    bans = (getattr(entity, "banned_rights", None), entity.default_banned_rights)
    can_read = not any(rights and rights.view_messages for rights in bans)
    can_post = creator or bool(administrator and administrator.post_messages)
    can_send_text = can_post if broadcast else (
        creator or administrator is not None or
        not any(rights and (rights.send_messages or rights.send_plain) for rights in bans)
    )
    media_rights = {}
    if not broadcast:
        for right in MEDIA_RIGHTS.values():
            restriction = right.removeprefix("can_")
            media_rights[right] = can_read and (
                creator or administrator is not None or not any(
                    rights and (rights.send_messages or rights.send_media or getattr(rights, restriction, False))
                    for rights in bans
                )
            )
    return AccountDialog(get_peer_id(entity), entity.title, getattr(entity, "username", None), chat_type, {
        "can_read": can_read,
        "can_send_text": can_read and can_send_text,
        "can_post": can_read and can_post if broadcast else None,
        "is_admin": creator or administrator is not None,
        "is_creator": creator,
        "can_delete_messages": creator or bool(administrator and administrator.delete_messages),
        **media_rights,
    })


@guarded_telegram_read
async def list_account_dialogs(phone: str) -> list[AccountDialog]:
    dialogs = {}
    try:
        async with asyncio.timeout(60):
            client = TelegramClient(
                str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
                receive_updates=False, flood_sleep_threshold=0, request_retries=0,
            )
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    raise DialogSyncError("unauthorized")
                async for dialog in client.iter_dialogs(ignore_migrated=True):
                    chat = account_dialog(dialog.entity)
                    if chat is not None:
                        dialogs[chat.chat_id] = chat
            finally:
                await client.disconnect()
    except DialogSyncError:
        raise
    except FloodWaitError as error:
        raise DialogSyncError("rate_limit", max(1, error.seconds), scope="account") from None
    except UnauthorizedError:
        raise DialogSyncError("unauthorized") from None
    except TimeoutError:
        raise DialogSyncError("timeout") from None
    except Exception:
        raise DialogSyncError("unavailable") from None
    return list(dialogs.values())


async def send_login_code(phone: str):
    client = TelegramClient(
        str(get_session_path(phone)),
        TELEGRAM_API_ID,
        TELEGRAM_API_HASH
    )

    await client.connect()

    try:
        if await client.is_user_authorized():
            await client.disconnect()
            return {"status": "already_authorized"}

        result = await client.send_code_request(phone)

        pending_clients[phone] = client
        pending_code_hashes[phone] = result.phone_code_hash

        return {"status": "code_sent"}

    except Exception:
        await client.disconnect()
        raise


async def complete_login(phone: str, code: str):
    client = pending_clients.get(phone)
    code_hash = pending_code_hashes.get(phone)

    if not client or not code_hash:
        raise ValueError("Спочатку потрібно запросити код авторизації")

    try:
        await client.sign_in(
            phone=phone,
            code=code,
            phone_code_hash=code_hash
        )

        return await finish_login(phone, client)

    except SessionPasswordNeededError:
        return {"status": "password_required"}


async def complete_password_login(phone: str, password: str):
    client = pending_clients.get(phone)

    if not client:
        raise ValueError("Спочатку потрібно запросити код авторизації")

    await client.sign_in(password=password)

    return await finish_login(phone, client)


def public_username(user) -> str | None:
    """Публічний username: основний або перший активний колекційний (у такого акаунта username = None)."""
    if user is None:
        return None
    if getattr(user, "username", None):
        return user.username
    return next((item.username for item in (getattr(user, "usernames", None) or ())
                 if getattr(item, "active", False) and item.username), None)


async def finish_login(phone: str, client: TelegramClient):
    me = await client.get_me()

    await client.disconnect()

    pending_clients.pop(phone, None)
    pending_code_hashes.pop(phone, None)

    return {
        "status": "authorized",
        "telegram_id": me.id,
        "username": public_username(me),
        "first_name": me.first_name
    }

    
@guarded_telegram_read
async def get_channel_posts(
    phone: str, channel: str | int, limit: int = 10, *,
    include_chat_id: bool = False, expected_chat_id: int | None = None,
):
    options = {"receive_updates": False, "flood_sleep_threshold": 0, "request_retries": 0} if expected_chat_id is not None else {}
    client = TelegramClient(
        str(get_session_path(phone)),
        TELEGRAM_API_ID,
        TELEGRAM_API_HASH,
        **options,
    )

    try:
        await client.connect()
        if not await client.is_user_authorized():
            if expected_chat_id is not None:
                raise DialogSyncError("unauthorized")
            raise ValueError("Telegram-акаунт не авторизований")

        identifier = channel.strip().lstrip("@") if isinstance(channel, str) else channel
        if isinstance(identifier, str):
            digits = identifier.removeprefix("-")
            if digits.isascii() and digits.isdigit():
                identifier = int(identifier)
        entity = await client.get_entity(identifier)
        chat_id = get_peer_id(entity) if include_chat_id or expected_chat_id is not None else None
        if expected_chat_id is not None and chat_id != expected_chat_id:
            raise ValueError("Telegram source identity changed")

        posts = []

        async for message in client.iter_messages(entity, limit=limit):
            if not message.message:
                continue

            posts.append({
                "id": message.id,
                "text": message.message,
                "date": message.date.isoformat(),
                "views": message.views or 0,
                "replies": (
                    message.replies.replies
                    if message.replies else 0
                )
            })
            if include_chat_id:
                posts[-1]["chat_id"] = chat_id
                posts[-1]["edit_date"] = message.edit_date.isoformat() if message.edit_date else None

        return posts

    finally:
        await client.disconnect()


@dataclass(frozen=True)
class ParserTelegramMessage:
    id: int
    date: datetime
    edit_date: datetime | None
    kind: str
    content: str
    has_contact_entity: bool = False


@guarded_telegram_read
async def read_parser_page(
    phone: str, chat_id: int, cursor: int, limit: int, *, before: datetime,
) -> list[ParserTelegramMessage]:
    if not 1 <= limit <= 50 or cursor < 0:
        raise ValueError("Invalid history page")
    await close_parser_client(phone)  # one connection per session at a time
    client = parser_client(TelegramClient(
        str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
        receive_updates=False, flood_sleep_threshold=0, request_retries=0,
    ))
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        entity = await client.get_entity(chat_id)
        if not isinstance(entity, (Channel, Chat)) or get_peer_id(entity) != chat_id:
            raise ValueError("Unexpected history source")
        results = []
        options = {"offset_id": cursor} if cursor else {"offset_date": before}
        async for message in client.iter_messages(entity, limit=limit, **options):
            media = type(message.media).__name__
            kind = {
                "MessageMediaPhoto": "photo", "MessageMediaDocument": "document",
                "MessageMediaPoll": "poll", "MessageMediaWebPage": "text",
            }.get(media, "text" if message.media is None else "other")
            if getattr(message, "action", None) is not None:
                kind = "service"
            private_entity = any(
                type(item).__name__ in {
                    "MessageEntityEmail", "MessageEntityPhone", "MessageEntityMention",
                    "MessageEntityMentionName", "MessageEntityTextUrl", "MessageEntityUrl",
                }
                for item in (getattr(message, "entities", None) or ())
            )
            results.append(ParserTelegramMessage(
                message.id, message.date, getattr(message, "edit_date", None), kind,
                getattr(message, "message", None) or "",
                private_entity or media in ("MessageMediaContact", "MessageMediaGeo", "MessageMediaVenue")
                or bool(getattr(message, "ttl_period", None)),
            ))
        return results
    finally:
        await client.disconnect()


@dataclass(frozen=True)
class ParserAuthorMessage:
    """Окрема проєкція для режиму «Автори повідомлень»: лише метадані, без тексту й телефонів.

    author_kind: user | bot | channel (публікація від імені каналу) | anonymous (анонімний адміністратор)
    | service (службова подія) | deleted (видалений акаунт). Автор — лише відправник повідомлення:
    згадки, підпис пересланого повідомлення й цитований користувач автором не є.
    """
    chat_id: int
    message_id: int
    date: datetime
    author_id: int | None
    author_kind: str
    username: str | None


def message_author(chat_id: int, message) -> ParserAuthorMessage:
    if getattr(message, "action", None) is not None:
        return ParserAuthorMessage(chat_id, message.id, message.date, None, "service", None)
    peer = getattr(message, "from_id", None)
    kind = type(peer).__name__
    if kind == "PeerChannel":
        # Від імені каналу або групи (анонімний адміністратор пише від імені самої групи).
        own_chat = get_peer_id(peer) == chat_id
        return ParserAuthorMessage(chat_id, message.id, message.date, None, "anonymous" if own_chat else "channel", None)
    if kind != "PeerUser":
        return ParserAuthorMessage(chat_id, message.id, message.date, None, "anonymous", None)
    sender = getattr(message, "sender", None)
    if isinstance(sender, User) and sender.deleted:
        return ParserAuthorMessage(chat_id, message.id, message.date, None, "deleted", None)
    username = None
    if isinstance(sender, User):
        username = sender.username or next((item.username for item in (getattr(sender, "usernames", None) or ())
                                            if getattr(item, "active", False)), None)
    bot = isinstance(sender, User) and bool(sender.bot)
    return ParserAuthorMessage(chat_id, message.id, message.date, peer.user_id, "bot" if bot else "user", username)


class SourceUnavailable(Exception):
    """Джерело для «Авторів повідомлень» недоступне акаунту: причина — службовий код без тексту чату."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class AuthorSource:
    """Результат перевірки джерела за публічним ім'ям: лише метадані чату, без учасників."""
    status: str  # available | not_member | not_group | channel | not_found | invalid | private
    chat_id: int | None = None
    title: str | None = None
    username: str | None = None
    chat_type: str | None = None


def author_source_entity(entity) -> AuthorSource:
    if isinstance(entity, User):
        return AuthorSource("not_group", username=entity.username)
    if not isinstance(entity, (Channel, Chat)):
        return AuthorSource("not_group")
    chat_id = get_peer_id(entity)
    title, username = getattr(entity, "title", None), getattr(entity, "username", None)
    if isinstance(entity, Channel) and entity.broadcast and not entity.megagroup:
        return AuthorSource("channel", chat_id, title, username, "channel")
    chat_type = "supergroup" if isinstance(entity, Channel) else "group"
    if getattr(entity, "left", False) or getattr(entity, "deactivated", False):
        return AuthorSource("not_member", chat_id, title, username, chat_type)
    return AuthorSource("available", chat_id, title, username, chat_type)


@guarded_telegram_read
async def resolve_author_source(phone: str, username: str) -> AuthorSource:
    """Знаходить публічну групу за ім'ям і перевіряє, чи акаунт уже її учасник. У групи не вступає."""
    from telethon.errors import UsernameInvalidError, UsernameNotOccupiedError
    from telethon.tl.functions.contacts import ResolveUsernameRequest
    client = TelegramClient(
        str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
        receive_updates=False, flood_sleep_threshold=0, request_retries=0,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        try:
            result = await client(ResolveUsernameRequest(username))
        except UsernameNotOccupiedError:
            return AuthorSource("not_found")
        except UsernameInvalidError:
            return AuthorSource("invalid")
        entity = next(iter(result.chats or result.users or ()), None)
        return author_source_entity(entity) if entity is not None else AuthorSource("not_found")
    finally:
        await client.disconnect()


@guarded_telegram_read
async def read_parser_authors_page(
    phone: str, chat_id: int, cursor: int, limit: int, *, before: datetime | None,
) -> list[ParserAuthorMessage]:
    """Сторінка метаданих авторів: та сама пагінація й межа 50 повідомлень, що в read_parser_page."""
    if not 1 <= limit <= 50 or cursor < 0:
        raise ValueError("Invalid history page")
    await close_parser_client(phone)  # one connection per session at a time
    client = parser_client(TelegramClient(
        str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
        receive_updates=False, flood_sleep_threshold=0, request_retries=0,
    ))
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        from telethon.errors import ChannelPrivateError, ChatAdminRequiredError
        try:
            entity = await client.get_entity(chat_id)
        except (ChannelPrivateError, ValueError):
            raise SourceUnavailable("private") from None
        if not isinstance(entity, (Channel, Chat)) or get_peer_id(entity) != chat_id:
            raise ValueError("Unexpected history source")
        if getattr(entity, "left", False):
            raise SourceUnavailable("not_member")  # у групи не вступаємо автоматично
        options = {"offset_id": cursor} if cursor else ({"offset_date": before} if before else {})
        try:
            return [message_author(chat_id, message)
                    async for message in client.iter_messages(entity, limit=limit, **options)]
        except (ChannelPrivateError, ChatAdminRequiredError):
            raise SourceUnavailable("private") from None
    finally:
        await client.disconnect()


@guarded_telegram_read
async def read_chat_admin_ids(phone: str, chat_id: int) -> set[int] | None:
    """ID адміністраторів групи для фільтра. Учасників не вивантажує; None — статус невідомий."""
    from telethon.tl.types import ChannelParticipantsAdmins
    client = TelegramClient(
        str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
        receive_updates=False, flood_sleep_threshold=0, request_retries=0,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        entity = await client.get_entity(chat_id)
        if not isinstance(entity, Channel) or get_peer_id(entity) != chat_id:
            return None  # для звичайної групи фільтр адміністраторів вивантажив би всіх учасників
        try:
            return {user.id async for user in client.iter_participants(entity, filter=ChannelParticipantsAdmins)}
        except FloodWaitError:
            raise
        except Exception:  # noqa: BLE001 — без прав на перелік адміністраторів статус лишається невідомим
            return None
    finally:
        await client.disconnect()


def rights_loss_reason(entity, dialog):
    """Відрізняє заборону для всієї групи від обмеження конкретного акаунта."""
    if dialog.chat_type == "channel":
        return "admin_required"
    if dialog.rights.get("is_admin"):
        return "access_lost"
    defaults = getattr(entity, "default_banned_rights", None)
    if defaults and (defaults.send_messages or defaults.send_plain or defaults.view_messages):
        return "posting_forbidden"
    if getattr(entity, "banned_rights", None):
        return "account_restricted"
    return "access_lost"


async def forum_reply_to(client, entity, dialog, topic_id):
    """Адресація публікації у форумній групі: ID підтвердженої гілки (None — гілка «General»).

    Без підтвердженої гілки, у видалену або закриту гілку нічого не надсилається; закриття й права
    адміністраторів не обходяться.
    """
    forum = isinstance(entity, Channel) and bool(getattr(entity, "forum", False))
    if not forum:
        if topic_id is not None:
            # Група перестала бути форумом: підтверджена гілка більше не діє, потрібна повторна перевірка.
            raise PublicationNotSent("Forum topic is unavailable", source_reason="forum_topic_missing")
        return None
    if topic_id is None:
        raise PublicationNotSent("Forum topic is not confirmed", source_reason="forum_topic_required")
    result = await client(GetForumTopicsByIDRequest(peer=entity, topics=[topic_id]))
    topic = next((item for item in result.topics if isinstance(item, ForumTopic) and item.id == topic_id), None)
    if topic is None:
        raise PublicationNotSent("Forum topic is unavailable", source_reason="forum_topic_missing")
    if topic.closed and not dialog.rights.get("is_admin"):
        raise PublicationNotSent("Forum topic is closed", source_reason="forum_topic_closed")
    return None if topic_id == 1 else topic_id


@serialized_telegram_session
async def publish_recruiting_announcement(phone: str, chat_id: int, text: str, can_send, *,
                                          attachment=None, media_kind=None, text_format="plain",
                                          topic_id=None) -> int:
    client = TelegramClient(
        str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
        receive_updates=False, flood_sleep_threshold=0, request_retries=0,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise PublicationNotSent("Recruiting account authorization is missing")
        entity = await client.get_entity(chat_id)
        dialog = account_dialog(entity)
        if dialog is None or dialog.chat_id != chat_id:
            left_chat = isinstance(entity, (Chat, Channel)) and entity.left and get_peer_id(entity) == chat_id
            source_reason = "removed" if left_chat else None
            raise PublicationNotSent("Publication source is unavailable", source_reason=source_reason)
        permission = "can_post" if dialog.chat_type == "channel" else "can_send_text"
        if dialog.chat_type not in ("channel", "group", "supergroup") or dialog.rights.get(permission) is not True:
            raise PublicationNotSent("Publication rights are unavailable", source_reason=rights_loss_reason(entity, dialog))
        reply_to = await forum_reply_to(client, entity, dialog, topic_id)
        # Звичайна група й «General» надсилаються без reply_to, як і раніше.
        addressing = {"reply_to": reply_to} if reply_to is not None else {}
        if not await can_send():
            raise PublicationNotSent("Publication approval was withdrawn")
        parse_mode = "md" if text_format == "markdown" else None
        if attachment is None:
            message = await client.send_message(entity, text, parse_mode=parse_mode, link_preview=False, **addressing)
        else:
            permission = MEDIA_RIGHTS.get(media_kind)
            if permission is None or dialog.rights.get(permission) is not True:
                raise PublicationNotSent("Publication media rights are unavailable")
            async with _publication_upload:
                if not await can_send():
                    raise PublicationNotSent("Publication approval was withdrawn")
                uploaded = await client.upload_file(str(attachment))
            if not await can_send():
                raise PublicationNotSent("Publication approval was withdrawn")
            media_options = {"force_document": True} if media_kind in ("document", "sticker") else {}
            if media_kind == "sticker":
                media_options.update(mime_type="image/webp", attributes=[
                    DocumentAttributeSticker(alt="🙂", stickerset=InputStickerSetEmpty()),
                ])
            message = await client.send_file(entity, uploaded, caption=text, parse_mode=parse_mode, **addressing,
                                             supports_streaming=media_kind == "video", **media_options)
            if media_kind == "sticker" and getattr(message, "message", None) != format_mailing_text(text, text_format)[0]:
                raise RuntimeError("Sticker caption outcome requires verification")
        if type(message.id) is not int or message.id <= 0:
            raise RuntimeError("Publication outcome is unavailable")
        return message.id
    finally:
        await client.disconnect()


@guarded_telegram_read
async def recruiting_publication_is_missing(phone: str, chat_id: int, message_id: int, *, metrics=None) -> bool:
    client = TelegramClient(
        str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
        receive_updates=False, flood_sleep_threshold=0, request_retries=0,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        entity = await client.get_entity(chat_id)
        chat = account_dialog(entity)
        if chat is None or chat.chat_id != chat_id or chat.chat_type not in ("group", "supergroup") or not chat.rights["can_read"]:
            raise DialogSyncError("unavailable")
        message = await client.get_messages(entity, ids=message_id)
        if message is not None and message.id != message_id:
            raise DialogSyncError("unavailable")
        missing = message is None or isinstance(message, MessageEmpty)
        if metrics is not None and not missing:
            reactions = getattr(getattr(message, "reactions", None), "results", None)
            metrics.update(
                views=getattr(message, "views", None),
                reactions=sum(item.count for item in reactions) if reactions is not None else None,
                replies=getattr(getattr(message, "replies", None), "replies", None),
            )
        return missing
    finally:
        await client.disconnect()


def _plain(text):
    return " ".join((text or "").split())


@guarded_telegram_read
async def find_own_publications(phone: str, chat_id: int, text: str, since: datetime, until: datetime) -> list[int]:
    """Лише читання: ID власних повідомлень акаунта в групі за проміжок часу, текст яких збігається з публікацією.

    Використовується для звірки публікацій із невідомим результатом. Нічого не надсилає.
    """
    client = TelegramClient(
        str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
        receive_updates=False, flood_sleep_threshold=0, request_retries=0,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        entity = await client.get_entity(chat_id)
        chat = account_dialog(entity)
        if chat is None or chat.chat_id != chat_id or chat.chat_type not in ("group", "supergroup") or not chat.rights["can_read"]:
            raise DialogSyncError("unavailable")
        wanted, found = _plain(text), []
        since = since.replace(tzinfo=timezone.utc) if since.tzinfo is None else since
        until = until.replace(tzinfo=timezone.utc) if until.tzinfo is None else until
        async for message in client.iter_messages(entity, from_user="me", offset_date=until, limit=50):
            if message.date is None or message.date < since:
                break
            if _plain(getattr(message, "message", None)) == wanted:
                found.append(message.id)
        return found
    finally:
        await client.disconnect()


@guarded_telegram_read
async def read_inbound_inquiry(phone: str, telegram_user_id: int, message_id: int) -> InboundInquiryMessage:
    client = TelegramClient(
        str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
        receive_updates=False, flood_sleep_threshold=0, request_retries=0,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        user = await client.get_entity(telegram_user_id)
        if not isinstance(user, User) or user.id != telegram_user_id or user.is_self or user.deleted:
            raise ValueError("Candidate conversation is unavailable")
        message = await client.get_messages(user, ids=message_id)
        if (
            message is None or message.id != message_id or message.out or message.sender_id != telegram_user_id
            or message.fwd_from is not None
        ):
            raise ValueError("Message is not a direct inbound inquiry")
        text = (message.message or "").strip()
        if not 1 <= len(text) <= 4000 or not isinstance(message.date, datetime):
            raise ValueError("Inquiry does not contain valid text")
        received = message.date
        if received.tzinfo is None:
            received = received.replace(tzinfo=timezone.utc)
        return InboundInquiryMessage(text, received.astimezone(timezone.utc).replace(tzinfo=None))
    finally:
        await client.disconnect()


@guarded_telegram_read
async def check_telegram_account(phone: str):
    await close_parser_client(phone)  # one connection per session at a time
    client = parser_client(TelegramClient(
        str(get_session_path(phone)),
        TELEGRAM_API_ID,
        TELEGRAM_API_HASH,
        flood_sleep_threshold=0,
    ))

    try:
        await client.connect()
        if not await client.is_user_authorized():
            return {
                "connected": False,
                "message": "Акаунт не авторизований"
            }

        me = await client.get_me()

        return {
            "connected": True,
            "telegram_id": me.id,
            "username": public_username(me),
            "first_name": me.first_name
        }

    finally:
        await client.disconnect()

@guarded_telegram_read
async def check_post_discussion(phone: str, channel: str, post_id: int):
    client = TelegramClient(
        str(get_session_path(phone)),
        TELEGRAM_API_ID,
        TELEGRAM_API_HASH
    )

    await client.connect()

    try:
        if not await client.is_user_authorized():
            raise ValueError("Telegram-акаунт не авторизований")

        username = channel.strip().lstrip("@")
        entity = await client.get_entity(username)

        result = await client(
            GetDiscussionMessageRequest(
                peer=entity,
                msg_id=post_id
            )
        )

        if not result.messages:
            return {
                "available": False,
                "message": "Обговорення для допису не знайдено"
            }

        return {
            "available": True,
            "message": "Обговорення знайдено"
        }

    finally:
        await client.disconnect()

"""Telegram-адаптери операторських операцій: власний профіль акаунта і таймер автовидалення пари власних акаунтів.

Клієнт створюється через ``telegram_service.TelegramClient``: спільна підміна в тестах блокує мережу й тут.
Читання проходять через ``guarded_telegram_read`` (одна дія на сесію, FloodWait -> обмеження акаунта),
зміни — через ``serialized_telegram_session`` з тим самим блокуванням сесії.
"""
from dataclasses import dataclass
from functools import wraps

from telethon import errors
from telethon.tl.functions.account import UpdateProfileRequest
from telethon.tl.functions.messages import SetHistoryTTLRequest
from telethon.tl.functions.photos import DeletePhotosRequest, GetUserPhotosRequest, UploadProfilePhotoRequest
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import InputPhoto, InputUserSelf, MessageActionSetMessagesTTL, MessageService, User

import telegram_service
from config import TELEGRAM_API_HASH, TELEGRAM_API_ID
from telegram_service import DialogSyncError, get_session_path, guarded_telegram_read, public_username, \
    serialized_telegram_session


class ProfileRejected(ValueError):
    """Telegram відхилив зміну профілю; reason — службовий код без вмісту."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class PeerUnavailable(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _client(phone):
    return telegram_service.TelegramClient(str(get_session_path(phone)), TELEGRAM_API_ID, TELEGRAM_API_HASH,
                                           receive_updates=False, flood_sleep_threshold=0, request_retries=0)


def _flood_guard(operation):
    """FloodWait під час зміни стає DialogSyncError(rate_limit): виконавець зупиняє дію цього акаунта."""
    @wraps(operation)
    async def run(*args, **kwargs):
        try:
            return await operation(*args, **kwargs)
        except errors.FloodWaitError as error:
            raise DialogSyncError("rate_limit", max(1, error.seconds), scope="account") from None
    return run


async def _connect(client):
    await client.connect()
    if not await client.is_user_authorized():
        raise DialogSyncError("unauthorized")


# ---------------------------------------------------------------- профіль

@dataclass(frozen=True)
class OwnProfile:
    user_id: int
    first_name: str
    last_name: str
    about: str
    username: str | None
    premium: bool
    photo_id: int | None


@guarded_telegram_read
async def read_own_profile(phone: str) -> OwnProfile:
    """Актуальні ім'я, прізвище й BIO власного профілю (не локальна назва акаунта в GramGPT)."""
    client = _client(phone)
    try:
        await _connect(client)
        full = await client(GetFullUserRequest(InputUserSelf()))
        user = next((item for item in full.users if isinstance(item, User) and item.is_self), None)
        if user is None:
            raise DialogSyncError("unavailable")
        return OwnProfile(user.id, user.first_name or "", user.last_name or "", full.full_user.about or "",
                          public_username(user), bool(getattr(user, "premium", False)),
                          getattr(user.photo, "photo_id", None))
    finally:
        await client.disconnect()


@serialized_telegram_session
@_flood_guard
async def update_own_profile(phone: str, *, first_name=None, last_name=None, about=None) -> None:
    """Змінює лише передані поля. Username, номер, приватність і фото не змінюються."""
    client = _client(phone)
    try:
        await _connect(client)
        try:
            await client(UpdateProfileRequest(first_name=first_name, last_name=last_name, about=about))
        except errors.AboutTooLongError:
            raise ProfileRejected("about_too_long") from None
        except errors.FirstNameInvalidError:
            raise ProfileRejected("first_name_invalid") from None
    finally:
        await client.disconnect()


@serialized_telegram_session
@_flood_guard
async def add_profile_photo(phone: str, path: str) -> int:
    """Додає нове фото профілю. Попередні фото лишаються. Повертає ID доданого зображення."""
    client = _client(phone)
    try:
        await _connect(client)
        try:
            uploaded = await client.upload_file(path)
            result = await client(UploadProfilePhotoRequest(file=uploaded))
        except (errors.PhotoInvalidDimensionsError, errors.PhotoCropSizeSmallError, errors.ImageProcessFailedError,
                errors.PhotoExtInvalidError, errors.PhotoInvalidError):
            raise ProfileRejected("photo_rejected") from None
        return result.photo.id
    finally:
        await client.disconnect()


@serialized_telegram_session
@_flood_guard
async def remove_added_photo(phone: str, photo_id: int) -> bool:
    """Видаляє лише фото з указаним ID (додане цією операцією). False — фото вже немає."""
    client = _client(phone)
    try:
        await _connect(client)
        photos = await client(GetUserPhotosRequest(InputUserSelf(), offset=0, max_id=0, limit=100))
        photo = next((item for item in photos.photos if getattr(item, "id", None) == photo_id), None)
        if photo is None:
            return False
        await client(DeletePhotosRequest([InputPhoto(photo.id, photo.access_hash, photo.file_reference)]))
        return True
    finally:
        await client.disconnect()


@guarded_telegram_read
async def has_profile_photo(phone: str, photo_id: int) -> bool:
    client = _client(phone)
    try:
        await _connect(client)
        photos = await client(GetUserPhotosRequest(InputUserSelf(), offset=0, max_id=0, limit=100))
        return any(getattr(item, "id", None) == photo_id for item in photos.photos)
    finally:
        await client.disconnect()


# ---------------------------------------------------------------- таймер автовидалення пари власних акаунтів

def ttl_supported() -> bool:
    return SetHistoryTTLRequest is not None and MessageActionSetMessagesTTL is not None


async def _own_peer(client, username, user_id):
    """Співрозмовник — лише вказаний власний акаунт: username має належати очікуваному Telegram ID."""
    try:
        entity = await client.get_entity(username)
    except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError, ValueError):
        raise PeerUnavailable("peer_not_found") from None
    if not isinstance(entity, User) or entity.id != user_id or entity.is_self or entity.bot or entity.deleted:
        raise PeerUnavailable("peer_mismatch")
    return entity


@guarded_telegram_read
async def read_sender_state(phone: str, peer_username: str, peer_user_id: int) -> dict:
    """Сторона відправника: чи є доступна історія з отримувачем і поточний таймер автовидалення."""
    client = _client(phone)
    try:
        await _connect(client)
        entity = await _own_peer(client, peer_username, peer_user_id)
        full = await client(GetFullUserRequest(entity))
        ttl = getattr(full.full_user, "ttl_period", None)
        messages = await client.get_messages(entity, limit=1)
        last = messages[0] if messages else None
        return {"has_history": last is not None, "last_message_id": last.id if last else None,
                "ttl": int(ttl or 0), "ttl_known": hasattr(full.full_user, "ttl_period")}
    finally:
        await client.disconnect()


@serialized_telegram_session
@_flood_guard
async def set_pair_ttl(phone: str, peer_username: str, peer_user_id: int, period: int) -> dict:
    """Змінює таймер лише в особистому діалозі з указаним власним акаунтом. Тексту не надсилає.

    Повертає прийняття запиту сервером і ID службового повідомлення з відповіді, якщо воно є.
    Відповідь сервера не підтверджує, що отримувач побачив подію.
    """
    client = _client(phone)
    try:
        await _connect(client)
        entity = await _own_peer(client, peer_username, peer_user_id)
        try:
            updates = await client(SetHistoryTTLRequest(peer=entity, period=period))
        except (errors.TtlPeriodInvalidError, errors.TtlDaysInvalidError):
            raise PeerUnavailable("ttl_rejected") from None
        except errors.PeerFloodError:
            # Обмеження Telegram на дії з іншими користувачами: дії акаунта зупиняються, обходу немає.
            raise PeerUnavailable("peer_flood") from None
        except (errors.UserPrivacyRestrictedError, errors.UserIsBlockedError):
            raise PeerUnavailable("privacy_restricted") from None
        message_id = None
        for update in getattr(updates, "updates", None) or ():
            message = getattr(update, "message", None)
            if isinstance(message, MessageService) and isinstance(message.action, MessageActionSetMessagesTTL):
                message_id = message.id
        return {"accepted": True, "message_id": message_id}
    finally:
        await client.disconnect()


@guarded_telegram_read
async def observe_pair(phone: str, peer_user_id: int, *, min_id: int = 0, dialogs_limit: int = 100) -> dict:
    """Сторона отримувача: список діалогів (лише кількість і наявність пари) і службові події таймера пари.

    Діалог не відкривається й не позначається прочитаним; ID інших співрозмовників не повертаються.
    """
    client = _client(phone)
    try:
        await _connect(client)
        count, dialog = 0, None
        async for item in client.iter_dialogs(limit=dialogs_limit):
            count += 1
            if isinstance(item.entity, User) and item.entity.id == peer_user_id:
                dialog = item
        if dialog is None:
            return {"dialog_count": count, "present": False, "events": [], "top_message_id": None}
        events = []
        async for message in client.iter_messages(dialog.entity, limit=20, min_id=min_id):
            if isinstance(message, MessageService) and isinstance(message.action, MessageActionSetMessagesTTL):
                events.append({"id": message.id, "at": message.date.isoformat() if message.date else None,
                               "period": int(message.action.period), "out": bool(message.out)})
        top = getattr(dialog, "message", None)
        return {"dialog_count": count, "present": True, "events": sorted(events, key=lambda row: row["id"]),
                "top_message_id": getattr(top, "id", None),
                "top_is_service": isinstance(top, MessageService)}
    finally:
        await client.disconnect()

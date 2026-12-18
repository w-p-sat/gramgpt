"""API модуля «Повідомлення»: особисті діалоги всіх підключених акаунтів в одному інтерфейсі.

Читання списків і історії (GET) працює лише з локальною базою, без звернень до Telegram. До Telegram
звертаються лише явні дії користувача:
- «Оновити», відкриття діалогу, прокручування історії;
- надсилання;
- позначки прочитано/непрочитано, закріплення, архів, сповіщення;
- перегляд вкладення.

Автоматична синхронізація окремо вмикається в налаштуваннях.

Зміни приймаються лише від інтерфейсу тієї самої версії контракту (заголовок X-Messenger-Contract). Інакше
сервер відповідає 409, тож новий інтерфейс зі старим процесом сервера не виконує дій з іншими правилами.
"""
import asyncio
import mimetypes
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from account_operations import record_flood
from automation_control import account_restricted
from messenger_ai import DEFAULT_SETTINGS as AI_DEFAULTS, EDIT_MODES, LANGUAGES, PROVIDERS, AIUnavailable, Assistant, \
    detect_language, transcript
from messenger_models import (
    MessengerAccountState, MessengerDialog, MessengerDialogTag, MessengerMessage, MessengerNote, MessengerSetting,
    MessengerTag, MessengerTemplate, MessengerTemplateCategory,
)
from messenger_receiver import MessengerReceiver
from messenger_sync import DEFAULT_SYNC, MIN_INTERVAL, PENDING_BASE, MessengerSync, apply_top, read_setting, unread_after, \
    store_messages, utc_now
from models import TelegramAccount
from telegram_service import DialogSyncError

CONTRACT = 1
MAX_TEXT = 4096
MAX_CAPTION = 1024
MAX_UPLOAD = 50 * 1024 * 1024
DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "messenger"
TABS = ("all", "unread", "unanswered", "important", "archive", "drafts")
TEMPLATE_VARIABLES = {"name": "Ім'я співрозмовника", "first_name": "Ім'я", "last_name": "Прізвище",
                      "username": "Username співрозмовника", "account": "Назва акаунта", "date": "Сьогоднішня дата",
                      "time": "Поточний час"}
DEFAULT_GENERAL = {"font_size": 14, "density": "comfortable", "avatars": True, "enter_sends": True,
                   "save_drafts": True, "mark_read_on_open": True}
DEFAULT_NOTIFY = {"sound": True, "visual": True, "system": False}
ERROR_TEXT = {
    "account_unavailable": "Акаунт відключено або вимкнено. Підключіть його в розділі «Акаунти».",
    "account_restricted": "Акаунт має чинне обмеження Telegram. Дію відкладено до завершення паузи.",
    "rate_limit": "Telegram тимчасово обмежив акаунт (FloodWait). Дію не виконано, повторіть після паузи.",
    "unauthorized": "Сесія акаунта не авторизована. Увійдіть повторно в розділі «Акаунти».",
    "peer_flood": "Telegram обмежив надсилання для цього акаунта (спам-обмеження). Дію не виконано.",
    "blocked": "Співрозмовник заблокував акаунт або видалений.",
    "privacy": "Налаштування приватності співрозмовника не дозволяють цю дію.",
    "too_long": "Повідомлення задовге для Telegram.",
    "empty": "Порожнє повідомлення.",
    "media_invalid": "Telegram не прийняв цей файл.",
    "too_large": "Файл завеликий (понад 50 МБ).",
    "peer_not_found": "Співрозмовника не знайдено в сесії акаунта. Оновіть діалоги.",
    "network": "Telegram тимчасово недоступний. Повторіть спробу.",
    "timeout": "Telegram не відповів вчасно. Повторіть спробу.",
    "telegram_error": "Telegram повернув помилку. Повторіть спробу.",
    "disconnected": "Акаунт відключено.",
    "contract_mismatch": "Інтерфейс і сервер GramGPT різних версій. Перезапустіть GramGPT (scripts/stop.ps1, потім "
                         "scripts/start.ps1).",
}
UNAVAILABLE = {"account_unavailable", "disconnected", "unauthorized"}


def stamp(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def error_detail(code, **extra):
    return {"code": code, "text": ERROR_TEXT.get(code, ERROR_TEXT["telegram_error"]), **extra}


def contract_guard(x_messenger_contract: Annotated[str | None, Header()] = None):
    if x_messenger_contract != str(CONTRACT):
        raise HTTPException(409, error_detail("contract_mismatch", server_contract=CONTRACT))


# ---------------------------------------------------------------- моделі запитів

class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SendInput(Strict):
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    reply_to_id: StrictInt | None = None
    client_key: str = Field(min_length=8, max_length=64)


class ActionInput(Strict):
    action: Literal["read", "unread", "pin", "unpin", "archive", "unarchive", "mute", "unmute", "important",
                    "unimportant"]
    max_id: StrictInt | None = Field(default=None, ge=0)  # для read: найновіше повідомлення, показане користувачу


class DraftInput(Strict):
    text: str = Field(max_length=MAX_TEXT)


class NoteInput(Strict):
    text: str = Field(min_length=1, max_length=5000)


class TagInput(Strict):
    name: str = Field(min_length=1, max_length=60)
    color: str = Field("#a3ff12", pattern=r"^#[0-9a-fA-F]{6}$")


class TagPatch(Strict):
    name: str | None = Field(None, min_length=1, max_length=60)
    color: str | None = Field(None, pattern=r"^#[0-9a-fA-F]{6}$")


class DialogTagsInput(Strict):
    tag_ids: list[StrictInt] = Field(max_length=50)


class CategoryInput(Strict):
    name: str = Field(min_length=1, max_length=80)


class TemplateInput(Strict):
    title: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    category_id: StrictInt | None = None
    favorite: StrictBool = False


class TemplatePatch(Strict):
    title: str | None = Field(None, min_length=1, max_length=120)
    text: str | None = Field(None, min_length=1, max_length=MAX_TEXT)
    category_id: StrictInt | None = None
    favorite: StrictBool | None = None
    clear_category: StrictBool = False


class GeneralSettings(Strict):
    font_size: int = Field(14, ge=12, le=18)
    density: Literal["compact", "comfortable"] = "comfortable"
    avatars: StrictBool = True
    enter_sends: StrictBool = True
    save_drafts: StrictBool = True
    mark_read_on_open: StrictBool = True  # застаріле: прочитання завжди автоматичне


class NotifySettings(Strict):
    sound: StrictBool = True
    visual: StrictBool = True
    system: StrictBool = False


class SyncSettings(Strict):
    auto: StrictBool = False
    interval: int = Field(120, ge=MIN_INTERVAL, le=3600)


class AISettings(Strict):
    provider: Literal[PROVIDERS] = "off"
    base_url: str = Field("", max_length=300)
    model: str = Field("", max_length=120)
    language: str = Field("uk", max_length=8)
    instructions: str = Field("", max_length=2000)
    use_env_key: StrictBool = True
    api_key: str | None = Field(None, max_length=400)
    clear_key: StrictBool = False


class AccountNotifyInput(Strict):
    notify: StrictBool


class SyncInput(Strict):
    account_ids: list[StrictInt] | None = Field(None, max_length=1000)


class RepliesInput(Strict):
    dialog_id: StrictInt
    count: int = Field(3, ge=1, le=5)
    variant: str | None = Field(None, max_length=MAX_TEXT)
    adjust: Literal["shorter", "longer"] | None = None


class EditInput(Strict):
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    mode: Literal[tuple(EDIT_MODES)]
    tone: str = Field("", max_length=60)
    instruction: str = Field("", max_length=1000)


class TranslateInput(Strict):
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    target: str = Field(max_length=8)
    source: str = Field("auto", max_length=8)


class AnalyzeInput(Strict):
    dialog_id: StrictInt


# ---------------------------------------------------------------- представлення

def account_status(account, state, restricted):
    if not account.enabled:
        return "disabled"
    if account.status != "connected":
        return "disconnected"
    if restricted:
        return "restricted"
    if state is not None and state.error in ("unauthorized",):
        return "unauthorized"
    if state is not None and state.error:
        return "error"
    return "connected"


def unanswered_clause():
    return (MessengerDialog.last_out.is_(False)) & (MessengerDialog.last_message_id > 0) & \
        (MessengerDialog.is_bot.is_(False))


def unread_clause():
    return (MessengerDialog.unread_count > 0) | (MessengerDialog.unread_mark.is_(True))


def dialog_view(dialog, account_names, tags=(), *, full=False):
    view = {
        "id": dialog.id, "account_id": dialog.account_id, "account": account_names.get(dialog.account_id, ""),
        "peer_id": dialog.peer_id, "title": dialog.title, "username": dialog.username, "is_bot": dialog.is_bot,
        "avatar": f"/api/messenger/avatars/dialog/{dialog.id}?v={dialog.photo_id}" if dialog.avatar_file else None,
        "preview": dialog.last_preview, "last_at": stamp(dialog.last_message_at), "last_out": dialog.last_out,
        "last_media": dialog.last_media, "unread": dialog.unread_count, "unread_mark": dialog.unread_mark,
        "pinned": dialog.pinned, "archived": dialog.archived, "muted": dialog.muted, "important": dialog.important,
        "has_draft": bool((dialog.draft_text or "").strip()), "tags": list(tags), "peer_status": dialog.peer_status,
        "reply_state": None if not dialog.last_message_id else "answered" if dialog.last_out else "unanswered",
        "attachment": dialog.last_media not in (None, "link", "service"),
    }
    if full:
        view.update({
            "first_name": dialog.first_name, "last_name": dialog.last_name, "phone": dialog.phone,
            "draft": dialog.draft_text or "", "first_message_at": stamp(dialog.first_message_at),
            "history_complete": dialog.history_complete, "last_message_id": dialog.last_message_id,
            "read_outbox_max_id": dialog.read_outbox_max_id, "synced_at": stamp(dialog.synced_at),
        })
    return view


def media_urls(message):
    if not message.media_kind or message.media_kind in ("link", "service", "other") or message.telegram_id is None:
        return {}
    base = f"/api/messenger/media/{message.id}"
    urls = {"url": base}
    if message.media_kind in ("photo", "video", "sticker", "round", "document"):
        urls["thumb"] = base + "?thumb=1"
    return urls


def message_view(message, dialog, replies):
    status = message.state
    if message.state == "sent" and message.out:
        status = "read" if message.telegram_id and message.telegram_id <= (dialog.read_outbox_max_id or 0) else "sent"
    reply = replies.get(message.reply_to_id) if message.reply_to_id else None
    return {
        "id": message.id, "telegram_id": message.telegram_id, "sort_key": message.sort_key, "date": stamp(message.date),
        "edit_date": stamp(message.edit_date), "out": message.out, "text": message.text,
        "reply_to": {"telegram_id": message.reply_to_id, "text": (reply.text or "")[:160] if reply else None,
                     "media_kind": reply.media_kind if reply else None, "out": reply.out if reply else None}
        if message.reply_to_id else None,
        "forward_from": message.forward_from, "media_kind": message.media_kind, "media": message.media or {},
        **media_urls(message), "links": message.links or [], "reactions": message.reactions or [],
        "status": status, "error": message.error,
        "error_text": ERROR_TEXT.get(message.error) if message.error else None, "retry_after": message.retry_after,
    }


# ---------------------------------------------------------------- маршрути

def messenger_router(sessions, adapter=None, assistant=None, media_dir=None, pause=None, stagger=None):
    """sessions — фабрика асинхронних сесій SQLAlchemy; adapter — Telegram-адаптер (у тестах підмінний).
    Приймач нових повідомлень запускається разом із фоновим циклом (router.sync.start_worker)."""
    if adapter is None:
        import messenger_telegram as adapter
    media_dir = Path(media_dir or DATA_DIR)
    sync = MessengerSync(sessions, adapter, media_dir, pause=pause)
    assistant = assistant or Assistant()
    router = APIRouter(prefix="/api/messenger")
    router.sync = sync
    sync.receiver = router.receiver = MessengerReceiver(sessions, sync, stagger=stagger)
    guard = [Depends(contract_guard)]

    async def get_db():
        async with sessions() as db:
            yield db

    DB = Annotated[AsyncSession, Depends(get_db)]

    async def names(db):
        return dict((await db.execute(select(TelegramAccount.id, TelegramAccount.name))).all())

    async def dialog_tags(db, ids):
        rows = (await db.execute(select(MessengerDialogTag.dialog_id, MessengerDialogTag.tag_id).where(
            MessengerDialogTag.dialog_id.in_(ids)))).all() if ids else []
        tags = {}
        for dialog_id, tag_id in rows:
            tags.setdefault(dialog_id, []).append(tag_id)
        return tags

    async def required_dialog(db, dialog_id):
        dialog = await db.get(MessengerDialog, dialog_id)
        if dialog is None:
            raise HTTPException(404, "Діалог не знайдено")
        return dialog

    async def settings_section(db, key, default):
        return await read_setting(db, key, default)

    async def save_section(db, key, value):
        row = await db.get(MessengerSetting, key)
        if row is None:
            db.add(MessengerSetting(key=key, value=value))
        else:
            row.value = value
        await db.commit()

    async def ai_config(db):
        settings = await settings_section(db, "ai", AI_DEFAULTS)
        secret = (await db.get(MessengerSetting, "ai_secret"))
        return settings, (secret.value if secret else {})

    async def send_block(db, dialog):
        account = await db.get(TelegramAccount, dialog.account_id)
        if account is None or not account.enabled or account.status != "connected":
            return "account_unavailable", None
        restriction = await db.scalar(select(account_restricted(account.id, utc_now())))
        if restriction:
            return "account_restricted", None
        return None, account

    def telegram_failure(error):
        if isinstance(error, DialogSyncError):
            return ("rate_limit", error.retry_after) if error.category == "rate_limit" else \
                ("unauthorized", None) if error.category == "unauthorized" else ("telegram_error", None)
        reason = getattr(error, "reason", None)
        if reason:
            return reason, getattr(error, "retry_after", None)
        if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
            return "timeout", None
        if isinstance(error, (ConnectionError, OSError)):
            return "network", None
        return "telegram_error", None

    async def remember_failure(db, account_id, code, retry_after):
        if code == "rate_limit":
            await record_flood(db, account_id, retry_after)
        if code in ("rate_limit", "unauthorized", "peer_flood"):
            state = await sync.account_state(db, account_id)
            state.error = code
            state.attempted_at = utc_now()

    def status_for(code):
        return 429 if code in ("rate_limit", "account_restricted", "peer_flood") else \
            409 if code in UNAVAILABLE or code in ("blocked", "privacy", "peer_not_found") else \
            413 if code == "too_large" else 422 if code in ("too_long", "empty", "media_invalid") else 502

    # ---------------- загальний стан

    async def totals(db, account_ids=None):
        base = select(MessengerDialog).where(MessengerDialog.archived.is_(False))
        unread = await db.scalar(select(func.coalesce(func.sum(case(
            (MessengerDialog.unread_count > 0, MessengerDialog.unread_count),
            (MessengerDialog.unread_mark.is_(True), 1), else_=0)), 0)).where(MessengerDialog.archived.is_(False)))
        unanswered = await db.scalar(select(func.count()).select_from(base.where(unanswered_clause()).subquery()))
        connected = await db.scalar(select(func.count()).select_from(TelegramAccount).where(
            TelegramAccount.enabled.is_(True), TelegramAccount.status == "connected"))
        return {"accounts_connected": connected, "unread": int(unread or 0), "unanswered": unanswered}

    @router.get("/info")
    async def info(db: DB):
        settings, secret = await ai_config(db)
        sync_settings = await settings_section(db, "sync", DEFAULT_SYNC)
        errors = await db.scalar(select(func.count()).select_from(MessengerAccountState).where(
            MessengerAccountState.error.is_not(None)))
        return {
            "contract": CONTRACT, "revision": sync.revision, "totals": await totals(db),
            "sync": {**sync.state, "started_at": stamp(sync.state["started_at"]),
                     "finished_at": stamp(sync.state["finished_at"]), "auto": sync_settings["auto"],
                     "interval": sync_settings["interval"], "errors": errors},
            "receiver": sync.receiver.summary(),
            "ai": {"provider": settings["provider"], "configured": settings["provider"] != "off"},
            "general": await settings_section(db, "general", DEFAULT_GENERAL),
            "notifications": await settings_section(db, "notifications", DEFAULT_NOTIFY),
            "variables": TEMPLATE_VARIABLES, "languages": LANGUAGES, "edit_modes": list(EDIT_MODES),
            "errors": ERROR_TEXT,
        }

    # ---------------- акаунти

    @router.get("/accounts")
    async def accounts(db: DB):
        rows = list(await db.scalars(select(TelegramAccount).order_by(TelegramAccount.id)))
        states = {row.account_id: row for row in await db.scalars(select(MessengerAccountState))}
        now = utc_now()
        counts = {account_id: (int(unread or 0), int(unanswered or 0), int(total or 0)) for account_id, unread, unanswered, total in (
            await db.execute(select(
                MessengerDialog.account_id,
                func.sum(case((MessengerDialog.archived.is_(True), 0), (MessengerDialog.unread_count > 0,
                         MessengerDialog.unread_count), (MessengerDialog.unread_mark.is_(True), 1), else_=0)),
                func.sum(case((MessengerDialog.archived.is_(False) & unanswered_clause(), 1), else_=0)),
                func.count(),
            ).group_by(MessengerDialog.account_id))).all()}
        result = []
        for account in rows:
            state = states.get(account.id)
            restricted = await db.scalar(select(account_restricted(account.id, now)))
            unread, unanswered, total = counts.get(account.id, (0, 0, 0))
            result.append({
                "id": account.id, "name": account.name, "username": account.username,
                "status": account_status(account, state, restricted),
                "avatar": f"/api/messenger/avatars/account/{account.id}?v={state.photo_id}"
                if state and state.avatar_file else None,
                "unread": unread, "unanswered": unanswered, "dialogs": total,
                "synced_at": stamp(state.synced_at) if state else None,
                "error": state.error if state else None,
                "error_text": ERROR_TEXT.get(state.error) if state and state.error else None,
                "retry_at": stamp(state.retry_at) if state else None,
                "notify": state.notify if state else True,
                "live": live_view(account.id),
            })
        return result

    @router.put("/accounts/{account_id}/notify", dependencies=guard)
    async def account_notify(account_id: int, data: AccountNotifyInput, db: DB):
        if await db.get(TelegramAccount, account_id) is None:
            raise HTTPException(404, "Акаунт не знайдено")
        state = await sync.account_state(db, account_id)
        state.notify = data.notify
        await db.commit()
        return {"account_id": account_id, "notify": data.notify}

    @router.post("/accounts/{account_id}/reconnect", dependencies=guard)
    async def reconnect(account_id: int, db: DB):
        """Повторне підключення: перевірка наявної сесії одним проходом синхронізації (без нового входу)."""
        account = await db.get(TelegramAccount, account_id)
        if account is None:
            raise HTTPException(404, "Акаунт не знайдено")
        state = await db.get(MessengerAccountState, account_id)
        if state is not None and state.error in ("unauthorized", "network", "timeout", "telegram_error"):
            state.error = None
            await db.commit()
        error = await sync.sync_account(account_id)
        return {"account_id": account_id, "ok": error is None, "error": error,
                "text": ERROR_TEXT.get(error) if error else "Підключення працює, діалоги оновлено."}

    # ---------------- синхронізація

    @router.get("/sync")
    async def sync_state():
        return {**sync.state, "started_at": stamp(sync.state["started_at"]),
                "finished_at": stamp(sync.state["finished_at"]), "revision": sync.revision}

    @router.post("/sync", status_code=202, dependencies=guard)
    async def start_sync(data: SyncInput | None = None):
        if not sync.start(data.account_ids if data else None):
            raise HTTPException(409, "Оновлення вже виконується")
        return await sync_state()

    def live_view(account_id):
        row = sync.receiver.status.get(account_id)
        if row is None:
            return None
        return {"state": row["state"], "error": row["error"], "error_text": ERROR_TEXT.get(row["error"]) if row["error"] else None,
                "retry_at": stamp(row["retry_at"]), "since": stamp(row["since"])}

    @router.get("/diagnostics")
    async def diagnostics(db: DB):
        accounts_view = await accounts(db)
        messages = await db.scalar(select(func.count()).select_from(MessengerMessage))
        failed = await db.scalar(select(func.count()).select_from(MessengerMessage).where(
            MessengerMessage.state == "failed"))
        cache = await asyncio.to_thread(lambda: sum(path.stat().st_size for path in media_dir.rglob("*") if path.is_file())
                                        if media_dir.exists() else 0)
        return {"contract": CONTRACT, "accounts": accounts_view, "messages": messages, "failed_messages": failed,
                "cache_bytes": cache, "sync": await sync_state()}

    # ---------------- діалоги

    @router.get("/dialogs")
    async def dialogs(db: DB, account_id: int | None = None, tab: Literal[TABS] = "all", search: str = "",
                      tag_id: int | None = None, offset: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=500)):
        query = select(MessengerDialog)
        if account_id is not None:
            query = query.where(MessengerDialog.account_id == account_id)
        if tab == "archive":
            query = query.where(MessengerDialog.archived.is_(True))
        else:
            query = query.where(MessengerDialog.archived.is_(False))
        if tab == "unread":
            query = query.where(unread_clause())
        elif tab == "unanswered":
            query = query.where(unanswered_clause())
        elif tab == "important":
            query = query.where(MessengerDialog.important.is_(True))
        elif tab == "drafts":
            query = query.where(func.trim(MessengerDialog.draft_text) != "")
        if tag_id is not None:
            query = query.where(MessengerDialog.id.in_(select(MessengerDialogTag.dialog_id).where(
                MessengerDialogTag.tag_id == tag_id)))
        query = query.order_by(MessengerDialog.pinned.desc(), MessengerDialog.last_message_at.desc().nulls_last(),
                               MessengerDialog.id.desc())
        rows = list(await db.scalars(query))
        needle = search.strip().casefold().lstrip("@")
        if needle:
            rows = [row for row in rows if needle in " ".join(filter(None, (
                row.title, row.username, row.last_preview, row.phone))).casefold()]
        total = len(rows)
        page = rows[offset:offset + limit]
        tags = await dialog_tags(db, [row.id for row in page])
        account_names = await names(db)
        return {"total": total, "rows": [dialog_view(row, account_names, tags.get(row.id, ())) for row in page]}

    @router.get("/dialogs/counts")
    async def dialog_counts(db: DB, account_id: int | None = None):
        """Лічильники вкладок списку діалогів (за вибраним акаунтом або всіма)."""
        def scoped(*conditions):
            query = select(func.count()).select_from(MessengerDialog).where(*conditions)
            return query.where(MessengerDialog.account_id == account_id) if account_id is not None else query
        active = MessengerDialog.archived.is_(False)
        return {
            "all": await db.scalar(scoped(active)),
            "unread": await db.scalar(scoped(active, unread_clause())),
            "unanswered": await db.scalar(scoped(active, unanswered_clause())),
            "important": await db.scalar(scoped(active, MessengerDialog.important.is_(True))),
            "archive": await db.scalar(scoped(MessengerDialog.archived.is_(True))),
            "drafts": await db.scalar(scoped(active, func.trim(MessengerDialog.draft_text) != "")),
        }

    @router.get("/dialogs/{dialog_id}")
    async def dialog(dialog_id: int, db: DB):
        row = await required_dialog(db, dialog_id)
        tags = await dialog_tags(db, [row.id])
        return dialog_view(row, await names(db), tags.get(row.id, ()), full=True)

    @router.get("/dialogs/{dialog_id}/messages")
    async def messages(dialog_id: int, db: DB, before: int | None = None, after: int | None = None,
                       limit: int = Query(50, ge=1, le=200), search: str = ""):
        """Лише локальна база. before — sort_key найстаршого показаного повідомлення; after — показати все від
        знайденого повідомлення до найновішого (перехід до результату пошуку, не більше 2000)."""
        dialog = await required_dialog(db, dialog_id)
        query = select(MessengerMessage).where(MessengerMessage.dialog_id == dialog_id)
        if search.strip():
            rows = [row for row in await db.scalars(query.order_by(MessengerMessage.sort_key))
                    if search.strip().casefold() in (row.text or "").casefold()]
            replies = {}
            return {"rows": [message_view(row, dialog, replies) for row in rows[-200:]], "has_more": False,
                    "history_complete": dialog.history_complete, "matches": len(rows)}
        if after is not None:
            rows = list(await db.scalars(query.where(MessengerMessage.sort_key >= after).order_by(
                MessengerMessage.sort_key).limit(2000)))
            older = await db.scalar(select(func.count()).select_from(MessengerMessage).where(
                MessengerMessage.dialog_id == dialog_id, MessengerMessage.sort_key < after))
            rows.reverse()
            limit = len(rows)
            has_more = bool(older)
        else:
            if before is not None:
                query = query.where(MessengerMessage.sort_key < before)
            rows = list(await db.scalars(query.order_by(MessengerMessage.sort_key.desc()).limit(limit + 1)))
            has_more = len(rows) > limit
        rows = list(reversed(rows[:limit]))
        reply_ids = {row.reply_to_id for row in rows if row.reply_to_id}
        replies = {row.telegram_id: row for row in await db.scalars(select(MessengerMessage).where(
            MessengerMessage.dialog_id == dialog_id, MessengerMessage.telegram_id.in_(reply_ids)))} if reply_ids else {}
        return {"rows": [message_view(row, dialog, replies) for row in rows], "has_more": has_more,
                "history_complete": dialog.history_complete}

    async def telegram_call(db, dialog, call):
        """Виконує дію в Telegram з урахуванням обмежень. Помилка — HTTPException з кодом і поясненням."""
        code, account = await send_block(db, dialog)
        if code:
            raise HTTPException(status_for(code), error_detail(code))
        try:
            return await call(account.phone)
        except Exception as error:  # noqa: BLE001
            code, retry_after = telegram_failure(error)
            await remember_failure(db, account.id, code, retry_after)
            await db.commit()
            sync.bump()
            raise HTTPException(status_for(code), error_detail(code, retry_after=retry_after)) from None

    @router.post("/dialogs/{dialog_id}/older", dependencies=guard)
    async def older(dialog_id: int, db: DB):
        """Попередня сторінка історії з Telegram — під час прокручування вгору."""
        dialog = await required_dialog(db, dialog_id)
        if dialog.history_complete:
            return {"added": 0, "history_complete": True}
        code, _ = await send_block(db, dialog)
        if code:
            raise HTTPException(status_for(code), error_detail(code))
        try:
            added, complete = await sync.load_older(dialog_id)
        except Exception as error:  # noqa: BLE001
            code, retry_after = telegram_failure(error)
            await remember_failure(db, dialog.account_id, code, retry_after)
            await db.commit()
            raise HTTPException(status_for(code), error_detail(code, retry_after=retry_after)) from None
        return {"added": added, "history_complete": complete}

    @router.post("/dialogs/{dialog_id}/refresh", dependencies=guard)
    async def refresh(dialog_id: int, db: DB):
        """Нові повідомлення відкритого діалогу з Telegram."""
        dialog = await required_dialog(db, dialog_id)
        code, account = await send_block(db, dialog)
        if code:
            raise HTTPException(status_for(code), error_detail(code))
        newest = await db.scalar(select(func.max(MessengerMessage.telegram_id)).where(
            MessengerMessage.dialog_id == dialog_id)) or 0
        error = await sync.fetch_newer(account.id, account.phone, dialog.id, dialog.peer_id, newest)
        if error:
            raise HTTPException(status_for(error), error_detail(error))
        return {"ok": True}

    @router.post("/dialogs/{dialog_id}/actions", dependencies=guard)
    async def dialog_action(dialog_id: int, data: ActionInput, db: DB):
        dialog = await required_dialog(db, dialog_id)
        action = data.action
        if action in ("important", "unimportant"):
            dialog.important = action == "important"
        else:
            peer = dialog.peer_id
            if action == "read":
                return await mark_dialog_read(db, dialog, data.max_id)
            else:
                flag, value = {"unread": ("unread", True), "pin": ("pinned", True), "unpin": ("pinned", False),
                               "archive": ("archived", True), "unarchive": ("archived", False),
                               "mute": ("muted", True), "unmute": ("muted", False)}[action]
                await telegram_call(db, dialog, lambda phone: adapter.set_dialog_flag(phone, peer, flag, value))
                setattr(dialog, "unread_mark" if flag == "unread" else flag, value)
        await db.commit()
        sync.bump()
        return await dialog_detail(db, dialog)

    async def mark_dialog_read(db, dialog, max_id):
        """Прочитання як у Telegram Desktop: спершу readHistory у Telegram, потім локальна база.

        Повідомлення, що прийшли після показаного користувачу (max_id), лишаються непрочитаними. Помилка Telegram
        не приховується: локальний стан не змінюється, а інтерфейс повторить спробу.
        """
        target = max(max_id or 0, 0) or dialog.last_message_id or 0
        clear_mark = bool(dialog.unread_mark)
        if not clear_mark and (dialog.read_inbox_max_id or 0) >= target and not dialog.unread_count:
            return await dialog_detail(db, dialog)  # уже прочитано: повторний запит у Telegram не потрібен
        peer = dialog.peer_id
        await telegram_call(db, dialog, lambda phone: adapter.mark_read(phone, peer, target, clear_mark=clear_mark))
        async with sync.write_lock(dialog.account_id):
            await db.refresh(dialog)
            dialog.read_inbox_max_id = max(dialog.read_inbox_max_id or 0, target)
            dialog.unread_count = await unread_after(db, dialog.id, dialog.read_inbox_max_id) \
                if target < (dialog.last_message_id or 0) else 0
            dialog.unread_mark = False
            await db.commit()
        sync.bump()
        return await dialog_detail(db, dialog)

    async def dialog_detail(db, dialog):
        tags = await dialog_tags(db, [dialog.id])
        return dialog_view(dialog, await names(db), tags.get(dialog.id, ()), full=True)

    @router.put("/dialogs/{dialog_id}/draft", dependencies=guard)
    async def save_draft(dialog_id: int, data: DraftInput, db: DB):
        dialog = await required_dialog(db, dialog_id)
        dialog.draft_text = data.text
        dialog.draft_updated_at = utc_now()
        await db.commit()
        sync.bump()
        return {"id": dialog.id, "has_draft": bool(data.text.strip()), "saved_at": stamp(dialog.draft_updated_at)}

    # ---------------- надсилання

    async def deliver(db, dialog, message, call):
        """Надсилає підготовлене локальне повідомлення. Успіх — лише після відповіді Telegram з ID повідомлення."""
        code, account = await send_block(db, dialog)
        if code:
            message.state, message.error = "failed", code
            await db.commit()
            sync.bump()
            raise HTTPException(status_for(code), error_detail(code, message=message_view(message, dialog, {})))
        try:
            row = await call(account.phone)
        except Exception as error:  # noqa: BLE001
            code, retry_after = telegram_failure(error)
            await remember_failure(db, account.id, code, retry_after)
            message.state, message.error, message.retry_after = "failed", code, retry_after
            await db.commit()
            sync.bump()
            raise HTTPException(status_for(code), error_detail(
                code, retry_after=retry_after, message=message_view(message, dialog, {}))) from None
        # Приймач може отримати те саме вихідне повідомлення одночасно: запис серіалізується з ним.
        async with sync.write_lock(dialog.account_id):
            await db.refresh(dialog)
            duplicate = await db.scalar(select(MessengerMessage).where(
                MessengerMessage.dialog_id == dialog.id, MessengerMessage.telegram_id == row["telegram_id"]))
            if duplicate is not None and duplicate.id != message.id:
                # Синхронізація або приймач уже записали це повідомлення: залишається один рядок.
                client_key = message.client_key
                await db.delete(message)
                await db.flush()
                duplicate.client_key = client_key
                message = duplicate
            for key in ("telegram_id", "date", "edit_date", "out", "text", "reply_to_id", "forward_from", "media_kind",
                        "media", "links", "reactions"):
                setattr(message, key, row.get(key))
            message.sort_key = row["telegram_id"]
            message.state, message.error, message.retry_after = "sent", None, None
            apply_top(dialog, row)
            dialog.draft_text = ""
            await db.commit()
        sync.bump()
        return message

    @router.post("/dialogs/{dialog_id}/messages", status_code=201, dependencies=guard)
    async def send(dialog_id: int, data: SendInput, db: DB):
        dialog = await required_dialog(db, dialog_id)
        text = data.text.strip()
        if not text:
            raise HTTPException(422, error_detail("empty"))
        existing = await db.scalar(select(MessengerMessage).where(
            MessengerMessage.dialog_id == dialog_id, MessengerMessage.client_key == data.client_key))
        if existing is not None and existing.state != "failed":
            return message_view(existing, dialog, {})  # повтор того самого запиту не надсилає вдруге
        message = existing or MessengerMessage(dialog_id=dialog_id, client_key=data.client_key, out=True, text=text,
                                               date=utc_now(), reply_to_id=data.reply_to_id, state="pending")
        message.state, message.error = "pending", None
        if existing is None:
            db.add(message)
            await db.flush()
            message.sort_key = PENDING_BASE + message.id
        await db.commit()
        peer, reply = dialog.peer_id, data.reply_to_id
        message = await deliver(db, dialog, message, lambda phone: adapter.send_text(phone, peer, text, reply_to=reply))
        return message_view(message, dialog, {})

    @router.post("/messages/{message_id}/retry", dependencies=guard)
    async def retry(message_id: int, db: DB):
        message = await db.get(MessengerMessage, message_id)
        if message is None or message.state != "failed":
            raise HTTPException(404, "Невдале повідомлення не знайдено")
        dialog = await required_dialog(db, message.dialog_id)
        message.state, message.error = "pending", None
        await db.commit()
        upload = (message.media or {}).get("upload")
        peer, reply, text = dialog.peer_id, message.reply_to_id, message.text
        if upload:
            path = media_dir / "uploads" / upload
            if not path.is_file():
                message.state, message.error = "failed", "media_invalid"
                await db.commit()
                raise HTTPException(422, error_detail("media_invalid"))
            kind, name = message.media_kind, (message.media or {}).get("name")
            message = await deliver(db, dialog, message, lambda phone: adapter.send_file(
                phone, peer, str(path), kind=kind, caption=text, file_name=name, reply_to=reply))
            await keep_upload(message, path)
        else:
            message = await deliver(db, dialog, message, lambda phone: adapter.send_text(phone, peer, text, reply_to=reply))
        return message_view(message, dialog, {})

    @router.delete("/messages/{message_id}", status_code=204, dependencies=guard)
    async def discard(message_id: int, db: DB):
        message = await db.get(MessengerMessage, message_id)
        if message is None or message.telegram_id is not None:
            raise HTTPException(404, "Видалити можна лише ненадіслане повідомлення")
        await db.delete(message)
        await db.commit()
        sync.bump()
        return Response(status_code=204)

    async def keep_upload(message, path):
        """Надісланий файл стає кешем вкладення: перегляд не завантажує його з Telegram повторно."""
        if message.telegram_id is None:
            return
        cache = media_dir / "cache"
        await asyncio.to_thread(cache.mkdir, parents=True, exist_ok=True)
        target = cache / f"{message.dialog_id}-{message.telegram_id}{path.suffix}"
        await asyncio.to_thread(path.replace, target)

    @router.post("/dialogs/{dialog_id}/attachments", status_code=201, dependencies=guard)
    async def attach(dialog_id: int, request: Request, db: DB,
                     kind: Literal["photo", "video", "document", "audio", "voice"],
                     name: str = Query(..., min_length=1, max_length=200), client_key: str = Query(..., min_length=8,
                                                                                                   max_length=64),
                     caption: str = Query("", max_length=MAX_CAPTION), reply_to_id: int | None = None):
        dialog = await required_dialog(db, dialog_id)
        existing = await db.scalar(select(MessengerMessage).where(
            MessengerMessage.dialog_id == dialog_id, MessengerMessage.client_key == client_key))
        if existing is not None:
            return message_view(existing, dialog, {})
        safe = re.sub(r"[^\w.\- ]+", "_", Path(name).name)[:120] or "file"
        suffix = Path(safe).suffix.lower()[:10]
        uploads = media_dir / "uploads"
        await asyncio.to_thread(uploads.mkdir, parents=True, exist_ok=True)
        stored = f"{uuid4().hex}{suffix}"
        path = uploads / stored
        size = 0
        try:
            with path.open("xb") as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise HTTPException(413, error_detail("too_large"))
                    output.write(chunk)
        except HTTPException:
            path.unlink(missing_ok=True)
            raise
        if not size:
            path.unlink(missing_ok=True)
            raise HTTPException(422, error_detail("empty"))
        mime = request.headers.get("content-type") or mimetypes.guess_type(safe)[0] or "application/octet-stream"
        message = MessengerMessage(dialog_id=dialog_id, client_key=client_key, out=True, text=caption.strip(),
                                   date=utc_now(), reply_to_id=reply_to_id, state="pending", media_kind=kind,
                                   media={"name": safe, "size": size, "mime": mime, "upload": stored})
        db.add(message)
        await db.flush()
        message.sort_key = PENDING_BASE + message.id
        await db.commit()
        peer, text = dialog.peer_id, caption.strip()
        message = await deliver(db, dialog, message, lambda phone: adapter.send_file(
            phone, peer, str(path), kind=kind, caption=text, file_name=safe, reply_to=reply_to_id))
        await keep_upload(message, path)
        return message_view(message, dialog, {})

    # ---------------- вкладення й аватари (ліниве завантаження з кешем)

    @router.get("/media/{message_id}")
    async def media(message_id: int, db: DB, thumb: bool = False):
        message = await db.get(MessengerMessage, message_id)
        if message is None or message.telegram_id is None or not message.media_kind:
            raise HTTPException(404, "Вкладення не знайдено")
        dialog = await required_dialog(db, message.dialog_id)
        cache = media_dir / "cache"
        stem = f"{dialog.id}-{message.telegram_id}" + ("-thumb" if thumb else "")
        found = await asyncio.to_thread(lambda: next(iter(sorted(cache.glob(stem + ".*"))), None) if cache.exists() else None)
        if found is None and thumb:
            full = await asyncio.to_thread(lambda: next(iter(sorted(cache.glob(f"{dialog.id}-{message.telegram_id}.*"))),
                                                        None) if cache.exists() else None)
            if full is not None and (message.media_kind == "photo" or full.suffix in (".jpg", ".jpeg", ".png", ".webp")):
                found = full
        if found is None:
            await asyncio.to_thread(cache.mkdir, parents=True, exist_ok=True)
            peer, telegram_id = dialog.peer_id, message.telegram_id
            path = await telegram_call(db, dialog, lambda phone: adapter.download_media(
                phone, peer, telegram_id, str(cache / stem), thumb=thumb))
            if not path:
                raise HTTPException(404, "Вкладення недоступне")
            found = Path(path)
        name = (message.media or {}).get("name") or found.name
        return FileResponse(found, filename=None if thumb else name, headers={"Cache-Control": "private, max-age=86400"},
                            content_disposition_type="inline")

    @router.get("/avatars/dialog/{dialog_id}")
    async def dialog_avatar(dialog_id: int, db: DB):
        dialog = await required_dialog(db, dialog_id)
        path = sync.avatar_dir / (dialog.avatar_file or "")
        if not dialog.avatar_file or not path.is_file():
            raise HTTPException(404, "Аватара немає")
        return FileResponse(path, headers={"Cache-Control": "private, max-age=604800"})

    @router.get("/avatars/account/{account_id}")
    async def account_avatar(account_id: int, db: DB):
        state = await db.get(MessengerAccountState, account_id)
        path = sync.avatar_dir / (state.avatar_file or "") if state else None
        if path is None or not state.avatar_file or not path.is_file():
            raise HTTPException(404, "Аватара немає")
        return FileResponse(path, headers={"Cache-Control": "private, max-age=604800"})

    # ---------------- медіа, файли, посилання діалогу

    @router.get("/dialogs/{dialog_id}/shared")
    async def shared(dialog_id: int, db: DB, kind: Literal["media", "files", "links"]):
        dialog = await required_dialog(db, dialog_id)
        query = select(MessengerMessage).where(MessengerMessage.dialog_id == dialog_id,
                                               MessengerMessage.telegram_id.is_not(None))
        if kind == "media":
            query = query.where(MessengerMessage.media_kind.in_(("photo", "video", "round")))
        elif kind == "files":
            query = query.where(MessengerMessage.media_kind.in_(("document", "audio", "voice")))
        else:
            query = query.where(MessengerMessage.links.is_not(None))
        rows = list(await db.scalars(query.order_by(MessengerMessage.sort_key.desc()).limit(500)))
        if kind == "links":
            links = []
            for row in rows:
                for url in row.links or []:
                    links.append({"url": url, "date": stamp(row.date), "out": row.out, "message_id": row.id,
                                  "title": (row.media or {}).get("title") if row.media_kind == "link" else None})
            return {"rows": links, "history_complete": dialog.history_complete}
        return {"rows": [message_view(row, dialog, {}) for row in rows], "history_complete": dialog.history_complete}

    # ---------------- нотатки

    @router.get("/dialogs/{dialog_id}/notes")
    async def notes(dialog_id: int, db: DB):
        await required_dialog(db, dialog_id)
        return [{"id": row.id, "text": row.text, "created_at": stamp(row.created_at), "updated_at": stamp(row.updated_at)}
                for row in await db.scalars(select(MessengerNote).where(MessengerNote.dialog_id == dialog_id).order_by(
                    MessengerNote.updated_at.desc()))]

    @router.post("/dialogs/{dialog_id}/notes", status_code=201, dependencies=guard)
    async def add_note(dialog_id: int, data: NoteInput, db: DB):
        await required_dialog(db, dialog_id)
        now = utc_now()
        row = MessengerNote(dialog_id=dialog_id, text=data.text.strip(), created_at=now, updated_at=now)
        db.add(row)
        await db.commit()
        return {"id": row.id, "text": row.text, "created_at": stamp(now), "updated_at": stamp(now)}

    @router.patch("/notes/{note_id}", dependencies=guard)
    async def edit_note(note_id: int, data: NoteInput, db: DB):
        row = await db.get(MessengerNote, note_id)
        if row is None:
            raise HTTPException(404, "Нотатку не знайдено")
        row.text, row.updated_at = data.text.strip(), utc_now()
        await db.commit()
        return {"id": row.id, "text": row.text, "created_at": stamp(row.created_at), "updated_at": stamp(row.updated_at)}

    @router.delete("/notes/{note_id}", status_code=204, dependencies=guard)
    async def delete_note(note_id: int, db: DB):
        row = await db.get(MessengerNote, note_id)
        if row is None:
            raise HTTPException(404, "Нотатку не знайдено")
        await db.delete(row)
        await db.commit()
        return Response(status_code=204)

    # ---------------- теги

    def tag_view(row):
        return {"id": row.id, "name": row.name, "color": row.color}

    @router.get("/tags")
    async def tags(db: DB):
        counts = dict((await db.execute(select(MessengerDialogTag.tag_id, func.count()).group_by(
            MessengerDialogTag.tag_id))).all())
        return [{**tag_view(row), "dialogs": counts.get(row.id, 0)}
                for row in await db.scalars(select(MessengerTag).order_by(MessengerTag.position, MessengerTag.id))]

    @router.post("/tags", status_code=201, dependencies=guard)
    async def add_tag(data: TagInput, db: DB):
        name = data.name.strip()
        if name.casefold() in {row.casefold() for row in await db.scalars(select(MessengerTag.name))}:
            raise HTTPException(409, "Тег з такою назвою вже існує")
        position = await db.scalar(select(func.coalesce(func.max(MessengerTag.position), 0))) + 1
        row = MessengerTag(name=name, color=data.color.lower(), position=position)
        db.add(row)
        await db.commit()
        return tag_view(row)

    @router.patch("/tags/{tag_id}", dependencies=guard)
    async def edit_tag(tag_id: int, data: TagPatch, db: DB):
        row = await db.get(MessengerTag, tag_id)
        if row is None:
            raise HTTPException(404, "Тег не знайдено")
        if data.name is not None:
            row.name = data.name.strip()
        if data.color is not None:
            row.color = data.color.lower()
        await db.commit()
        sync.bump()
        return tag_view(row)

    @router.delete("/tags/{tag_id}", status_code=204, dependencies=guard)
    async def delete_tag(tag_id: int, db: DB):
        row = await db.get(MessengerTag, tag_id)
        if row is None:
            raise HTTPException(404, "Тег не знайдено")
        await db.execute(delete(MessengerDialogTag).where(MessengerDialogTag.tag_id == tag_id))
        await db.delete(row)
        await db.commit()
        sync.bump()
        return Response(status_code=204)

    @router.put("/dialogs/{dialog_id}/tags", dependencies=guard)
    async def set_tags(dialog_id: int, data: DialogTagsInput, db: DB):
        dialog = await required_dialog(db, dialog_id)
        ids = list(dict.fromkeys(data.tag_ids))
        known = set(await db.scalars(select(MessengerTag.id).where(MessengerTag.id.in_(ids)))) if ids else set()
        if known != set(ids):
            raise HTTPException(422, "Невідомий тег")
        await db.execute(delete(MessengerDialogTag).where(MessengerDialogTag.dialog_id == dialog_id))
        for tag_id in ids:
            db.add(MessengerDialogTag(dialog_id=dialog_id, tag_id=tag_id))
        await db.commit()
        sync.bump()
        return await dialog_detail(db, dialog)

    # ---------------- шаблони

    def template_view(row):
        return {"id": row.id, "title": row.title, "text": row.text, "category_id": row.category_id,
                "favorite": row.favorite, "updated_at": stamp(row.updated_at)}

    @router.get("/templates")
    async def templates(db: DB):
        categories = [{"id": row.id, "name": row.name} for row in await db.scalars(select(MessengerTemplateCategory).order_by(
            MessengerTemplateCategory.position, MessengerTemplateCategory.id))]
        rows = [template_view(row) for row in await db.scalars(select(MessengerTemplate).order_by(
            MessengerTemplate.favorite.desc(), MessengerTemplate.title))]
        return {"categories": categories, "templates": rows, "variables": TEMPLATE_VARIABLES}

    @router.post("/template-categories", status_code=201, dependencies=guard)
    async def add_category(data: CategoryInput, db: DB):
        name = data.name.strip()
        if name.casefold() in {row.casefold() for row in await db.scalars(select(MessengerTemplateCategory.name))}:
            raise HTTPException(409, "Категорія з такою назвою вже існує")
        position = await db.scalar(select(func.coalesce(func.max(MessengerTemplateCategory.position), 0))) + 1
        row = MessengerTemplateCategory(name=name, position=position)
        db.add(row)
        await db.commit()
        return {"id": row.id, "name": row.name}

    @router.patch("/template-categories/{category_id}", dependencies=guard)
    async def rename_category(category_id: int, data: CategoryInput, db: DB):
        row = await db.get(MessengerTemplateCategory, category_id)
        if row is None:
            raise HTTPException(404, "Категорію не знайдено")
        row.name = data.name.strip()
        await db.commit()
        return {"id": row.id, "name": row.name}

    @router.delete("/template-categories/{category_id}", status_code=204, dependencies=guard)
    async def delete_category(category_id: int, db: DB):
        row = await db.get(MessengerTemplateCategory, category_id)
        if row is None:
            raise HTTPException(404, "Категорію не знайдено")
        for template in await db.scalars(select(MessengerTemplate).where(MessengerTemplate.category_id == category_id)):
            template.category_id = None
        await db.delete(row)
        await db.commit()
        return Response(status_code=204)

    async def valid_category(db, category_id):
        if category_id is not None and await db.get(MessengerTemplateCategory, category_id) is None:
            raise HTTPException(422, "Невідома категорія")

    @router.post("/templates", status_code=201, dependencies=guard)
    async def add_template(data: TemplateInput, db: DB):
        await valid_category(db, data.category_id)
        now = utc_now()
        row = MessengerTemplate(title=data.title.strip(), text=data.text, category_id=data.category_id,
                                favorite=data.favorite, created_at=now, updated_at=now)
        db.add(row)
        await db.commit()
        return template_view(row)

    @router.patch("/templates/{template_id}", dependencies=guard)
    async def edit_template(template_id: int, data: TemplatePatch, db: DB):
        row = await db.get(MessengerTemplate, template_id)
        if row is None:
            raise HTTPException(404, "Шаблон не знайдено")
        if data.category_id is not None:
            await valid_category(db, data.category_id)
            row.category_id = data.category_id
        if data.clear_category:
            row.category_id = None
        for key in ("title", "text", "favorite"):
            value = getattr(data, key)
            if value is not None:
                setattr(row, key, value.strip() if key == "title" else value)
        row.updated_at = utc_now()
        await db.commit()
        return template_view(row)

    @router.post("/templates/{template_id}/duplicate", status_code=201, dependencies=guard)
    async def duplicate_template(template_id: int, db: DB):
        row = await db.get(MessengerTemplate, template_id)
        if row is None:
            raise HTTPException(404, "Шаблон не знайдено")
        now = utc_now()
        copy = MessengerTemplate(title=f"{row.title} (копія)"[:120], text=row.text, category_id=row.category_id,
                                 favorite=False, created_at=now, updated_at=now)
        db.add(copy)
        await db.commit()
        return template_view(copy)

    @router.delete("/templates/{template_id}", status_code=204, dependencies=guard)
    async def delete_template(template_id: int, db: DB):
        row = await db.get(MessengerTemplate, template_id)
        if row is None:
            raise HTTPException(404, "Шаблон не знайдено")
        await db.delete(row)
        await db.commit()
        return Response(status_code=204)

    # ---------------- налаштування

    @router.get("/settings")
    async def settings(db: DB):
        ai, secret = await ai_config(db)
        import os
        return {"general": await settings_section(db, "general", DEFAULT_GENERAL),
                "notifications": await settings_section(db, "notifications", DEFAULT_NOTIFY),
                "sync": await settings_section(db, "sync", DEFAULT_SYNC),
                "ai": {**ai, "api_key_set": bool(secret.get("api_key")),
                       "env_key_available": bool(os.getenv("GEMINI_API_KEY"))}}

    @router.put("/settings/general", dependencies=guard)
    async def put_general(data: GeneralSettings, db: DB):
        await save_section(db, "general", data.model_dump())
        sync.bump()
        return data.model_dump()

    @router.put("/settings/notifications", dependencies=guard)
    async def put_notifications(data: NotifySettings, db: DB):
        await save_section(db, "notifications", data.model_dump())
        return data.model_dump()

    @router.put("/settings/sync", dependencies=guard)
    async def put_sync(data: SyncSettings, db: DB):
        await save_section(db, "sync", data.model_dump())
        sync.bump()
        return data.model_dump()

    @router.put("/settings/ai", dependencies=guard)
    async def put_ai(data: AISettings, db: DB):
        values = data.model_dump(exclude={"api_key", "clear_key"})
        if values["language"] not in LANGUAGES:
            raise HTTPException(422, "Невідома мова відповідей")
        values["base_url"] = values["base_url"].strip()
        await save_section(db, "ai", values)
        secret = await db.get(MessengerSetting, "ai_secret")
        if data.clear_key and secret is not None:
            await db.delete(secret)
            await db.commit()
        elif data.api_key:
            if secret is None:
                db.add(MessengerSetting(key="ai_secret", value={"api_key": data.api_key.strip()}))
            else:
                secret.value = {"api_key": data.api_key.strip()}
            await db.commit()
        sync.bump()
        return await settings(db)

    # ---------------- AI (лише пропозиції тексту; нічого не надсилає)

    async def ai_call(coroutine):
        try:
            return await coroutine
        except AIUnavailable as error:
            raise HTTPException(503, {"code": error.code, "text": error.text}) from None

    async def context_of(db, dialog_id):
        dialog = await required_dialog(db, dialog_id)
        rows = list(await db.scalars(select(MessengerMessage).where(
            MessengerMessage.dialog_id == dialog_id, MessengerMessage.telegram_id.is_not(None)).order_by(
            MessengerMessage.sort_key.desc()).limit(30)))
        account = await db.get(TelegramAccount, dialog.account_id)
        messages = [{"out": row.out, "text": row.text, "media_kind": row.media_kind} for row in reversed(rows)]
        if not messages:
            raise HTTPException(422, {"code": "no_context", "text": "У діалозі ще немає завантажених повідомлень."})
        return transcript(messages, dialog.title or "Співрозмовник", account.name if account else "Оператор")

    @router.post("/ai/replies", dependencies=guard)
    async def ai_replies(data: RepliesInput, db: DB):
        settings_value, secret = await ai_config(db)
        context = await context_of(db, data.dialog_id)
        if data.variant is not None and data.adjust is None:
            raise HTTPException(422, "Вкажіть, як змінити варіант")
        variants = await ai_call(assistant.replies(settings_value, secret, context, count=data.count,
                                                   variant=data.variant, adjust=data.adjust))
        return {"variants": variants}

    @router.post("/ai/edit", dependencies=guard)
    async def ai_edit(data: EditInput, db: DB):
        settings_value, secret = await ai_config(db)
        return {"text": await ai_call(assistant.edit(settings_value, secret, data.text, data.mode, tone=data.tone,
                                                     instruction=data.instruction))}

    @router.post("/ai/translate", dependencies=guard)
    async def ai_translate(data: TranslateInput, db: DB):
        if data.target not in LANGUAGES:
            raise HTTPException(422, "Невідома мова перекладу")
        settings_value, secret = await ai_config(db)
        detected = detect_language(data.text) if data.source == "auto" else data.source
        text = await ai_call(assistant.translate(settings_value, secret, data.text, data.target, data.source))
        return {"text": text, "detected": detected}

    @router.get("/ai/detect")
    async def ai_detect(text: str = Query(..., max_length=MAX_TEXT)):
        return {"language": detect_language(text)}

    @router.post("/ai/analyze", dependencies=guard)
    async def ai_analyze(data: AnalyzeInput, db: DB):
        settings_value, secret = await ai_config(db)
        context = await context_of(db, data.dialog_id)
        return await ai_call(assistant.analyze(settings_value, secret, context))

    @router.post("/ai/test", dependencies=guard)
    async def ai_test(db: DB):
        settings_value, secret = await ai_config(db)
        await ai_call(assistant.check(settings_value, secret))
        return {"ok": True, "text": "Підключення до AI працює."}

    return router

"""Визначення мови груп кампанії за доступною історією Telegram.

Коли в базі недостатньо повідомлень групи, оператор однією дією запускає читання останніх повідомлень
погоджених груп кампанії. Читання виконує акаунт кампанії, який уже є учасником групи з правом читання.
- Між читаннями діє пауза; одночасно виконується одне завдання.
- FloodWait, обмеження чи відсутня авторизація акаунта зупиняють читання цим акаунтом до кінця завдання.
  Групи такого акаунта не передаються іншим акаунтам, а отримують причину.
- Тексти повідомлень не зберігаються: записуються лише мова, кількість зразків і причина.
- Ручна мова групи не перезаписується.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from telethon import errors
from telethon.utils import get_peer_id

from automation_control import account_restricted
from mailing_languages import group_language_expression, vote_language
from mailing_models import MailingGroupLanguage, MailingProfile
from mailing_preparation import source_reasons, telegram_client
from mailing_service import get_options, imported_group_ids
from models import TelegramAccount, TelegramAccountChat
from parser_api import stamp
from parser_service import write_transaction
from telegram_service import DialogSyncError, guarded_telegram_read, telegram_read_retry_after
from vacancy_api import utc_now

logger = logging.getLogger(__name__)

HISTORY_LIMIT = 60
READ_PAUSE = 1.5
READ_TIMEOUT = 30
METHOD = "telegram_history"
# Причини, з яких мову групи не визначено. Показуються в симуляції.
REASONS = ("language_not_analyzed", "language_few_messages", "language_no_reader", "language_flood_wait",
           "language_account_restricted", "language_account_unauthorized", "language_unavailable")


@guarded_telegram_read
async def read_group_texts(phone: str, chat_id: int, limit: int = HISTORY_LIMIT) -> list[str] | None:
    """Останні текстові повідомлення групи. None — група недоступна для читання цим акаунтом."""
    client = telegram_client(phone)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise DialogSyncError("unauthorized")
        try:
            entity = await client.get_entity(chat_id)
            if get_peer_id(entity) != chat_id:
                return None
            texts = []
            async for message in client.iter_messages(entity, limit=limit):
                if message.message:
                    texts.append(message.message[:1500])
            return texts
        except (errors.ChannelPrivateError, errors.ChannelInvalidError, errors.ChatAdminRequiredError,
                errors.ChatForbiddenError, ValueError):
            return None
    finally:
        await client.disconnect()


@dataclass
class LanguageJob:
    profile_id: int
    plan: list
    id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "running"
    checked: int = 0
    detected: int = 0
    reasons: dict = field(default_factory=dict)
    skipped: int = 0
    started_at: object = field(default_factory=utc_now)
    finished_at: object = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)

    def view(self):
        return {"id": self.id, "profile_id": self.profile_id, "status": self.status, "total": len(self.plan),
                "checked": self.checked, "detected": self.detected, "reasons": self.reasons, "skipped": self.skipped,
                "started_at": stamp(self.started_at),
                "finished_at": stamp(self.finished_at) if self.finished_at else None}


async def store_language(db, chat_id, language, samples, reason, now):
    row = await db.get(MailingGroupLanguage, chat_id) or MailingGroupLanguage(chat_id=chat_id)
    if row.manual is not None:
        return False
    # Невдале читання не стирає мову, уже визначену раніше.
    if language == "unknown" and row.detected not in (None, "unknown") and reason != "language_few_messages":
        return False
    row.detected, row.samples, row.analyzed_at = language, samples, now
    row.method, row.reason = METHOD, None if language != "unknown" else reason
    db.add(row)
    return True


async def run_detection(sessions, job, phones):
    limited = {}
    reads = 0
    try:
        for chat_id, account_id in job.plan:
            if job.stop.is_set():
                break
            reason, language, samples = None, "unknown", 0
            phone = phones[account_id]
            if account_id in limited:
                reason = limited[account_id]
            elif telegram_read_retry_after(phone):
                reason = limited[account_id] = "language_flood_wait"
            else:
                async with sessions() as db:
                    if await db.scalar(select(account_restricted(account_id, utc_now()))):
                        reason = limited[account_id] = "language_account_restricted"
            if reason is None:
                if reads:
                    try:
                        await asyncio.wait_for(job.stop.wait(), READ_PAUSE)
                        break
                    except TimeoutError:
                        pass
                reads += 1
                try:
                    async with asyncio.timeout(READ_TIMEOUT):
                        texts = await read_group_texts(phone, chat_id)
                except asyncio.CancelledError:
                    raise
                except DialogSyncError as error:
                    reason = {"rate_limit": "language_flood_wait",
                              "unauthorized": "language_account_unauthorized"}.get(error.category)
                    if reason:
                        limited[account_id] = reason
                    else:
                        reason = "language_unavailable"
                    texts = None
                except (TimeoutError, OSError):
                    reason, texts = "language_unavailable", None
                if texts is None:
                    reason = reason or "language_unavailable"
                else:
                    language, samples = vote_language(texts)
                    if language == "unknown":
                        reason = "language_few_messages"
            async with sessions() as db:
                await write_transaction(db)
                await store_language(db, chat_id, language, samples, reason, utc_now())
                await db.commit()
            job.checked += 1
            if language != "unknown":
                job.detected += 1
            else:
                job.reasons[reason] = job.reasons.get(reason, 0) + 1
        job.status = "stopped" if job.stop.is_set() else "finished"
    except asyncio.CancelledError:
        job.status = "stopped"
        raise
    except Exception:
        logger.exception("Помилка визначення мови груп")
        job.status = "failed"
    finally:
        job.finished_at = utc_now()


class DetectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool = False


async def unknown_groups(db, options):
    rows = await db.execute(select(MailingGroupLanguage.chat_id, group_language_expression()).where(
        MailingGroupLanguage.chat_id.in_(options.chat_ids)))
    known = {chat_id for chat_id, language in rows if language != "unknown"}
    return [chat_id for chat_id in options.chat_ids if chat_id not in known]


async def readers(db, options, profile_id, chat_ids):
    """Акаунти кампанії, що вже є учасниками групи з правом читання; без вступу до груп."""
    imported = await imported_group_ids(db, profile_id) if options.account_group_sources else set()
    rows = await db.execute(select(TelegramAccountChat.telegram_chat_id, TelegramAccount.id, TelegramAccount.phone).join(
        TelegramAccount, TelegramAccount.id == TelegramAccountChat.account_id,
    ).where(
        TelegramAccountChat.telegram_chat_id.in_(chat_ids), TelegramAccountChat.account_id.in_(options.account_ids),
        TelegramAccountChat.active.is_(True), TelegramAccountChat.rights["can_read"].as_boolean().is_(True),
        TelegramAccount.status == "connected", TelegramAccount.enabled.is_(True),
    ).order_by(TelegramAccount.id))
    result, phones = {}, {}
    for chat_id, account_id, phone in rows:
        if options.account_group_sources.get(account_id) == "imported" and chat_id not in imported:
            continue
        result.setdefault(chat_id, []).append(account_id)
        phones[account_id] = phone
    return result, phones


def add_language_routes(router, DB, *, required):
    state = {"job": None, "task": None}

    def running():
        job = state["job"]
        return job is not None and job.status in ("running", "stopping")

    @router.post("/profiles/{profile_id}/languages/detect", status_code=202)
    async def start_detection(profile_id: int, data: DetectInput, db: DB):
        """Читає доступну історію погоджених груп кампанії з невизначеною мовою. Без вступу й повідомлень."""
        if not data.confirm:
            raise HTTPException(422, "Підтвердьте читання історії груп у Telegram")
        if running():
            raise HTTPException(409, "Визначення мови вже виконується")
        row = await required(db, MailingProfile, profile_id)
        options = get_options(row)
        pending = await unknown_groups(db, options)
        reasons = await source_reasons(db, pending)
        approved = [chat_id for chat_id in pending if reasons[chat_id] is None]
        if not approved:
            raise HTTPException(422, "Немає погоджених груп кампанії з невизначеною мовою")
        choices, phones = await readers(db, options, row.id, approved)
        plan, load, now = [], {}, utc_now()
        await write_transaction(db)
        for chat_id in approved:
            accounts = choices.get(chat_id)
            if not accounts:
                await store_language(db, chat_id, "unknown", 0, "language_no_reader", now)
                continue
            # Читання розподіляються між акаунтами, щоб не навантажувати один акаунт.
            account = min(accounts, key=lambda item: (load.get(item, 0), item))
            load[account] = load.get(account, 0) + 1
            plan.append((chat_id, account))
        await db.commit()
        job = LanguageJob(profile_id=profile_id, plan=plan, skipped=len(pending) - len(approved))
        missing = len(approved) - len(plan)
        if missing:
            job.reasons["language_no_reader"] = missing
        if not plan:
            job.status, job.finished_at = "finished", utc_now()
        state["job"] = job
        if plan:
            sessions = async_sessionmaker(db.bind, expire_on_commit=False)
            state["task"] = asyncio.create_task(run_detection(sessions, job, phones))
        return job.view()

    @router.get("/profiles/{profile_id}/languages/detect")
    async def detection_status(profile_id: int):
        job = state["job"]
        if job is None or job.profile_id != profile_id:
            return {"status": "idle", "profile_id": profile_id, "busy": running()}
        return job.view()

    @router.post("/profiles/{profile_id}/languages/detect/stop")
    async def stop_detection(profile_id: int):
        job = state["job"]
        if job is None or job.profile_id != profile_id:
            raise HTTPException(404, "Визначення мови не запущено")
        if job.status == "running":
            job.status = "stopping"
            job.stop.set()
        return job.view()


"""Праймінг: пакетні завдання з розкладом (перевірка власних акаунтів).

- Відправники — підключені акаунти GramGPT; кожен отримувач має чинне підтвердження власності, прив'язане до
  Telegram ID: власний підключений акаунт GramGPT (розпізнається автоматично — його username і Telegram ID
  читаються з його ж авторизованої сесії) або разове підтвердження через бота перевірки (керується в «Налаштуваннях»).
  Введений довільний username ніколи не вважається підтвердженим. Підтвердження перевіряється сервером під час
  створення завдання й повторно перед кожною дією.
- Симуляція (без Telegram) лишилася лише для автоматичних тестів: інтерфейс її не пропонує, а сервер приймає її
  тільки з PRIMING_ALLOW_SIMULATION=1. Історичні результати симуляції зберігаються з позначкою «Симуляція».
- Один планувальник на завдання (не на отримувача). Стан завдання, акаунтів і дій — у SQLite; браузер не потрібен.
- Пауза завдання чи окремого акаунта не зачіпає інших. FloodWait і PeerFlood зупиняють дії акаунта без передачі
  його отримувачів іншим акаунтам. Після перезапуску дія з невідомим результатом не повторюється: спершу звірка.
"""
import asyncio
import csv
import hashlib
import io
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import priming
import priming_verify
from account_antispam import antispam_blocked
from account_operations import AccountOperationEvent, AccountOperationItem, AccountOperationJob, block_reason, \
    create_job, record_flood, stamp, utc_now
from account_operations_models import (
    PrimingBotState, PrimingDraft, PrimingRecipient, PrimingTaskAccount, PrimingVerificationToken,
)
from automation_control import account_restricted
from message_authors import csv_cell
from models import CoordinatorRestriction, CoordinatorTask, TelegramAccount, TelegramAccountAvailability, \
    TelegramAccountFolder, TelegramAccountFolderMember
from priming_schedule import (
    ERRORS as RECIPIENT_ERRORS, MAX_CONCURRENCY, MAX_REAL_CONCURRENCY, MAX_RECIPIENTS, MAX_SENDERS,
    REAL_ACTION_SECONDS, REAL_MIN_ACTION_GAP, SIM_ACTION_SECONDS, Window, build_plan, hms_seconds, human_duration,
    normalize_username, parse_recipients, plan_view,
)

logger = logging.getLogger(__name__)

MODULE = "priming_batch"
# Версія контракту між інтерфейсом і сервером праймінгу. Змінюється, коли змінюються типові значення чи поля
# запуску. 3 — режим лише явний, симуляція тільки в тестах.
CONTRACT = 3
POLL = 30  # секунд: найдовша пауза планувальника між перевірками стану
TOKEN_TTL = timedelta(minutes=30)
ACTIVE = ("queued", "running", "waiting", "stopping")
CONTROLLABLE = ("queued", "running", "waiting", "paused")
FINISHED = ("completed", "partially_completed", "cancelled", "failed", "recovery_required")
ERROR_ITEMS = ("failed", "restore_required", "needs_reconcile")
RESULT_FILTERS = ("all", "success", "confirmed", "unconfirmed", "errors", "skipped", "pending", "simulation")
UNAVAILABLE = ("account_missing", "disabled", "disconnected", "account_unauthorized")
RESTRICTED = ("account_restricted", "flood_wait", "peer_flood", "sender_antispam")
MESSAGES = {
    "no_senders": "Виберіть хоча б одного відправника.",
    "too_many_senders": f"Не більше {MAX_SENDERS} відправників.",
    "unknown_senders": "Деяких відправників не знайдено — оновіть вибір.",
    "no_recipients": "Додайте хоча б одного отримувача.",
    "invalid_recipients": "Виправте або видаліть некоректні рядки отримувачів.",
    "over_limit": f"Не більше {MAX_RECIPIENTS} унікальних отримувачів.",
    "zero_start_gap": "Пауза між стартами акаунтів не може бути нульовою.",
    "zero_action_gap": "Пауза між діями одного акаунта не може бути нульовою.",
    "real_action_gap": f"Для перевірки власних акаунтів пауза між діями одного акаунта — щонайменше "
                       f"{REAL_MIN_ACTION_GAP // 60} хв.",
    "real_concurrency": f"Для перевірки власних акаунтів — не більше {MAX_REAL_CONCURRENCY} одночасних операцій.",
    "window": "Перевірте робочі години, дні та часовий пояс.",
    "too_long": "Розклад триває понад 14 днів — зменште паузи або кількість отримувачів.",
    "senders_unavailable": "Деякі відправники вимкнені, не підключені або мають антиспам-обмеження.",
    "unverified": "Жоден отримувач не є підключеним акаунтом GramGPT і не має підтвердження власності.",
    "simulation_disabled": "Симуляція доступна лише в автоматичних тестах.",
    "mode_missing": "Запит не вказує режим виконання. Завдання не створено: режим ніколи не підставляється мовчки.",
    "contract_mismatch": "Інтерфейс і сервер GramGPT різних версій. Перезапустіть GramGPT (scripts/stop.ps1, потім scripts/start.ps1) і повторіть запуск.",
    "conflict": "Деякі відправники вже виконують інше завдання праймінгу.",
    "ttl_unsupported": "Поточна версія клієнта Telegram не підтримує зміну таймера.",
}
REASONS = {
    **priming.REASONS,
    "cancelled": "Завдання зупинено оператором", "account_stopped": "Акаунт зупинено оператором",
    "verification_revoked": "Підтвердження власності відкликано або видалено",
    "verification_changed": "Username отримувача змінився після підтвердження",
    "flood_wait": "FloodWait: Telegram попросив зачекати", "account_unauthorized": "Сесія акаунта не авторизована",
    "timeout": "Час очікування Telegram вичерпано", "telegram_unavailable": "Telegram недоступний",
    "error": "Помилка виконання", "restart": "Перервано перезапуском", "interrupted": "Результат дії невідомий: "
    "перервано перезапуском, дію не повторено", "interrupted_restored": "Перервано перезапуском; таймер відновлено, "
    "дію не повторено", "account_missing": "Акаунт не знайдено", "disabled": "Акаунт вимкнено",
    "disconnected": "Акаунт не підключено", "emergency_stop": "Діє аварійна зупинка",
    "account_restricted": "Діє обмеження Telegram", "account_busy": "Акаунт зайнятий іншим завданням",
    "unverified": "Немає підтвердження власності отримувача: username пропущено",
}


def iso(value):
    return stamp(value)


def parse_instant(value):
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


class Clock:
    """Час планувальника. У тестах підміняється керованим годинником."""

    def now(self):
        return utc_now()

    async def sleep(self, seconds):
        await asyncio.sleep(max(0.0, seconds))


# ---------------------------------------------------------------- вхідні дані

class Duration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hours: StrictInt = Field(0, ge=0, le=23)
    minutes: StrictInt = Field(0, ge=0, le=59)
    seconds: StrictInt = Field(0, ge=0, le=59)

    def total(self):
        return hms_seconds(self.model_dump())


class TaskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field("Праймінг", min_length=1, max_length=120)
    sender_ids: list[StrictInt] = Field(default_factory=list, max_length=MAX_SENDERS + 1)
    recipients_text: str = Field("", max_length=20000)
    start_gap: Duration = Duration(minutes=1)
    action_gap: Duration = Duration(minutes=5)
    timezone: str = Field("Europe/Kyiv", max_length=64)
    all_day: StrictBool = True
    work_start: str = Field("09:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    work_end: str = Field("18:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    days: list[StrictInt] = Field(default_factory=lambda: list(range(7)), max_length=7)
    concurrency: StrictInt = Field(1, ge=1, le=MAX_CONCURRENCY)
    mode: Literal["simulation", "real"] = "real"  # симуляція — лише для автоматичних тестів
    start_at: datetime | None = None  # необов'язковий запланований старт (типово — зараз)

    @field_validator("sender_ids")
    @classmethod
    def unique_senders(cls, value):
        return list(dict.fromkeys(value))

    @field_validator("days")
    @classmethod
    def valid_days(cls, value):
        if any(not 0 <= day <= 6 for day in value):
            raise ValueError("Дні тижня 0–6")
        return sorted(set(value))


class StartInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: TaskConfig
    # Версія контракту інтерфейсу. Сервер старішої версії відхиляє невідоме поле (extra="forbid"), тож новий
    # інтерфейс ніколи не запускає завдання через застарілий процес із іншими типовими значеннями.
    contract: StrictInt | None = None
    request_key: str | None = Field(None, min_length=8, max_length=64)


class DraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    config: dict = Field(default_factory=dict)

    @field_validator("config")
    @classmethod
    def bounded(cls, value):
        import json
        if len(json.dumps(value, ensure_ascii=False)) > 65536:
            raise ValueError("Чернетка завелика")
        return value


class DraftPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(None, min_length=1, max_length=120)
    config: dict | None = None
    autosave: StrictBool = False  # автозбереження не змінює точку відновлення

    @field_validator("config")
    @classmethod
    def bounded(cls, value):
        return DraftInput.bounded(value) if value is not None else value


class SelectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["all", "folder", "first"]
    folder_id: StrictInt | None = None
    count: StrictInt | None = Field(None, ge=1, le=MAX_SENDERS)
    only_available: StrictBool = True
    query: str = Field("", max_length=100)


class AccountsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_ids: list[StrictInt] = Field(min_length=1, max_length=50)


class TokenInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=100)


class TokenBatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    usernames: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(min_length=1,
                                                                                  max_length=MAX_RECIPIENTS)


class ParseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field("", max_length=200000)


# ---------------------------------------------------------------- перевірка налаштувань

async def recipient_records(db, usernames):
    if not usernames:
        return {}
    rows = await db.scalars(select(PrimingRecipient).where(
        PrimingRecipient.username.in_(usernames), PrimingRecipient.revoked_at.is_(None)))
    return {row.username: row for row in rows}


async def owned_accounts(db, usernames):
    """Підключені власні акаунти GramGPT, чий username (прочитаний з їхньої сесії) збігається з отримувачем.
    Акаунт, підтвердження якого оператор відкликав, автоматично не розпізнається."""
    if not usernames:
        return {}
    revoked = select(PrimingRecipient.account_id).where(
        PrimingRecipient.account_id.is_not(None), PrimingRecipient.revoked_at.is_not(None))
    rows = await db.scalars(select(TelegramAccount).where(
        func.lower(TelegramAccount.username).in_(usernames), TelegramAccount.enabled.is_(True),
        TelegramAccount.status == "connected", TelegramAccount.id.not_in(revoked)).order_by(TelegramAccount.id))
    owned = {}
    for row in rows:
        owned.setdefault(row.username.lower(), row)
    return owned


async def remember_recipient(db, user_id, username, method, label, account_id=None, *, reactivate=True):
    """Запис підтвердження, прив'язаний до Telegram ID. Без reactivate відкликаний оператором запис не оживає."""
    username = (username or "").lower() or None
    row = await db.scalar(select(PrimingRecipient).where(PrimingRecipient.telegram_user_id == user_id))
    if row is not None and row.revoked_at is not None and not reactivate:
        return row
    if username:
        # Username міг перейти до іншої людини: старий запис втрачає його, підтвердження не переноситься.
        await db.execute(update(PrimingRecipient).where(
            PrimingRecipient.username == username, PrimingRecipient.telegram_user_id != user_id).values(
            username=None))
    if row is None:
        row = PrimingRecipient(telegram_user_id=user_id)
        db.add(row)
    row.username, row.method, row.label, row.account_id = username, method, label, account_id
    row.verified_at, row.revoked_at = utc_now(), None
    return row


async def sender_state(db, account_ids, now):
    """Доступність акаунтів для реальних дій: (недоступні, зайняті іншим праймінгом)."""
    unavailable = []
    for account in await db.scalars(select(TelegramAccount).where(TelegramAccount.id.in_(account_ids))):
        if not account.enabled or account.status != "connected" or await db.scalar(
                select(antispam_blocked(account.id))):
            unavailable.append(account.id)
    busy = set(await db.scalars(select(PrimingTaskAccount.account_id).join(
        AccountOperationJob, AccountOperationJob.id == PrimingTaskAccount.job_id).where(
        AccountOperationJob.module == MODULE, AccountOperationJob.status.in_(ACTIVE + ("paused",)),
        PrimingTaskAccount.account_id.in_(account_ids), PrimingTaskAccount.control != "stopped")))
    return unavailable, sorted(busy)


async def evaluate(db, config: TaskConfig, now, adapter=None):
    """Перевірка налаштувань і попередній розклад. Нічого не змінює й не звертається до Telegram."""
    errors = []
    parsed = parse_recipients(config.recipients_text)
    accounts = {row.id: row for row in await db.scalars(select(TelegramAccount).where(
        TelegramAccount.id.in_(config.sender_ids)))} if config.sender_ids else {}
    senders = [account_id for account_id in config.sender_ids if account_id in accounts]
    names = {account_id: accounts[account_id].name for account_id in senders}
    if not config.sender_ids:
        errors.append("no_senders")
    elif len(config.sender_ids) > MAX_SENDERS:
        errors.append("too_many_senders")
    elif len(senders) != len(config.sender_ids):
        errors.append("unknown_senders")
    if not parsed["usernames"]:
        errors.append("no_recipients")
    if parsed["invalid"]:
        errors.append("invalid_recipients")
    if parsed["over_limit"]:
        errors.append("over_limit")
    start_gap, action_gap = config.start_gap.total(), config.action_gap.total()
    if start_gap == 0 and len(senders) > 1:
        errors.append("zero_start_gap")
    if action_gap == 0:
        errors.append("zero_action_gap")
    real = config.mode == "real"
    if real and action_gap and action_gap < REAL_MIN_ACTION_GAP:
        errors.append("real_action_gap")
    if real and config.concurrency > MAX_REAL_CONCURRENCY:
        errors.append("real_concurrency")
    try:
        window = Window.from_config(config.model_dump())
    except ValueError:
        window = None
        errors.append("window")
    verified = await recipient_records(db, parsed["usernames"]) if parsed["usernames"] else {}
    owned = await owned_accounts(db, [name for name in parsed["usernames"] if name not in verified]) if real else {}
    unverified = [name for name in parsed["usernames"] if name not in verified and name not in owned]
    unavailable, busy = [], []
    if real and senders:
        unavailable, busy = await sender_state(db, senders, now)
        if unavailable:
            errors.append("senders_unavailable")
        if busy:
            errors.append("conflict")
        if unverified and len(unverified) == len(parsed["usernames"]):
            # Непідтверджені отримувачі пропускаються із записом у журналі; запуск блокується, лише якщо
            # підтверджених немає зовсім. Дії з непідтвердженими username не виконуються ніколи.
            errors.append("unverified")
        if adapter is not None and not adapter.ttl_supported():
            errors.append("ttl_unsupported")
    preview = None
    skipped = set(unverified) if real else set()
    recipients = [name for name in parsed["usernames"][:MAX_RECIPIENTS] if name not in skipped]
    if window and senders and recipients and action_gap:
        start = parse_instant(config.start_at.isoformat()) if config.start_at else now
        plan = build_plan(senders, recipients, start=max(start, now), start_gap=start_gap, action_gap=action_gap,
                          window=window, concurrency=config.concurrency,
                          action_seconds=REAL_ACTION_SECONDS if real else SIM_ACTION_SECONDS)
        if "too_long" in plan["warnings"]:
            errors.append("too_long")
        preview = {**plan_view(plan, names), "plan": plan}
    return {"errors": errors, "parsed": parsed, "senders": senders, "names": names, "window": window,
            "start_gap": start_gap, "action_gap": action_gap, "verified": verified, "owned": owned,
            "unverified": unverified, "unavailable": unavailable, "busy": busy, "preview": preview}


def evaluation_view(result):
    parsed = result["parsed"]
    preview = dict(result["preview"]) if result["preview"] else None
    if preview:
        preview.pop("plan", None)
    return {
        "errors": [{"code": code, "text": MESSAGES[code]} for code in result["errors"]],
        "recipients": {key: parsed[key] for key in ("total", "unique", "duplicates", "invalid", "over_limit")},
        "verified": len(parsed["usernames"]) - len(result["unverified"]), "unverified": result["unverified"][:200],
        "own_accounts": len(result["owned"]) + sum(row.method == "account" for row in result["verified"].values()),
        "unavailable": result["unavailable"], "busy": result["busy"],
        "start_gap": {"seconds": result["start_gap"], "text": human_duration(result["start_gap"])},
        "action_gap": {"seconds": result["action_gap"], "text": human_duration(result["action_gap"])},
        "preview": preview,
    }


# ---------------------------------------------------------------- журнал

async def note(db, job_id, kind, item_id=None, *, account_id=None, recipient=None, level="info", category=None,
               **detail):
    db.add(AccountOperationEvent(job_id=job_id, item_id=item_id, at=utc_now(), kind=kind, detail={
        **detail, "account_id": account_id, "recipient": recipient, "level": level, "category": category}))


# ---------------------------------------------------------------- планувальник

class PrimingScheduler:
    """Один асинхронний виконавець на завдання. Керування (пауза, зупинка) читається з SQLite перед кожним кроком."""

    def __init__(self, sessions, runner, adapter, clock=None):
        self.sessions, self.runner, self.adapter = sessions, runner, adapter
        self.clock = clock or Clock()
        self.wakes: dict[int, asyncio.Event] = {}
        self.own_ids: dict[int, int] = {}

    def running(self, job_id):
        return self.runner.running(job_id)

    def spawn(self, job_id):
        if self.running(job_id):
            self.wake(job_id)
            return
        self.wakes[job_id] = asyncio.Event()
        self.runner.tasks[job_id] = asyncio.create_task(self.drive(job_id))

    def wake(self, job_id):
        event = self.wakes.get(job_id)
        if event:
            event.set()

    async def set_status(self, db, job_id, status, allowed=("queued", "running", "waiting"), reason=None):
        result = await db.execute(update(AccountOperationJob).where(
            AccountOperationJob.id == job_id, AccountOperationJob.status.in_(allowed)).values(
            status=status, reason=reason, updated_at=utc_now(),
            **({"finished_at": utc_now()} if status in FINISHED else {})))
        return result.rowcount

    async def drive(self, job_id):
        inflight: dict[int, tuple[int, asyncio.Task]] = {}  # дія → (акаунт, виконавець)
        try:
            while True:
                delay = await self.step(job_id, inflight)
                if delay is None:
                    if inflight:
                        await asyncio.gather(*(task for _, task in inflight.values()), return_exceptions=True)
                        inflight.clear()
                        continue
                    return
                event = self.wakes.setdefault(job_id, asyncio.Event())
                sleeper = asyncio.ensure_future(self.clock.sleep(delay))
                waker = asyncio.ensure_future(event.wait())
                await asyncio.wait({sleeper, waker, *(task for _, task in inflight.values())},
                                   return_when=asyncio.FIRST_COMPLETED)
                for task in (sleeper, waker):
                    task.cancel()
                event.clear()
                for item_id in [key for key, (_, task) in inflight.items() if task.done()]:
                    inflight.pop(item_id)
        except asyncio.CancelledError:
            for _, task in inflight.values():
                task.cancel()
            raise

    async def step(self, job_id, inflight):
        """Один крок: запускає дії, час яких настав. Повертає паузу до наступної перевірки або None — вихід."""
        now = self.clock.now()
        async with self.sessions() as db:
            job = await db.get(AccountOperationJob, job_id)
            if job is None:
                return None
            if job.status == "stopping":
                if inflight:
                    return POLL
                await self.cancel_pending(db, job_id)
                await self.set_status(db, job_id, "cancelled", allowed=("stopping",))
                await note(db, job_id, "cancelled", level="warning")
                await db.commit()
                return None
            if job.status not in ("queued", "running", "waiting"):
                return POLL if inflight else None
            config = job.payload["config"]
            window = Window.from_config(config)
            real = job.payload["mode"] == "real"
            accounts = {row.account_id: row for row in await db.scalars(select(PrimingTaskAccount).where(
                PrimingTaskAccount.job_id == job_id))}
            pending = list(await db.scalars(select(AccountOperationItem).where(
                AccountOperationItem.job_id == job_id, AccountOperationItem.status == "pending",
            ).order_by(AccountOperationItem.position)))
            if not pending and not inflight:
                await self.finish(db, job)
                await db.commit()
                return None
            busy_accounts = {account_id for account_id, _ in inflight.values()}
            next_due, launch = None, []
            first = {}
            for item in pending:
                first.setdefault(item.account_id, item)
            for account_id, item in first.items():
                state = accounts[account_id]
                if state.control != "active" or account_id in busy_accounts:
                    state.next_at = None
                    continue
                due = parse_instant(item.data["planned_at"])
                if state.last_start_at:
                    due = max(due, state.last_start_at + timedelta(seconds=config["action_gap_seconds"]))
                due = window.next_allowed(due)
                state.next_at = due
                if due > now or len(inflight) >= config["concurrency"]:
                    next_due = due if next_due is None else min(next_due, due)
                    continue
                if real:
                    reason = await self.real_block(db, item)
                    if reason == "emergency_stop":
                        await self.set_status(db, job_id, "paused", reason="emergency_stop")
                        await note(db, job_id, "paused", level="warning", category="emergency_stop")
                        await db.commit()
                        return POLL if inflight else None
                    if reason:
                        if state.block != reason:
                            await note(db, job_id, "account_blocked", account_id=account_id, level="warning",
                                       category=reason)
                        state.block = reason
                        state.retry_at = await self.retry_at(db, account_id) if reason == "account_restricted" \
                            else None
                        continue
                # Умови перевіряються в момент запису: пауза завдання чи акаунта з API не пропускає дію.
                claimed = await db.execute(update(AccountOperationItem).where(
                    AccountOperationItem.id == item.id, AccountOperationItem.status == "pending",
                    select(AccountOperationJob.id).where(
                        AccountOperationJob.id == job_id,
                        AccountOperationJob.status.in_(("queued", "running", "waiting"))).exists(),
                    select(PrimingTaskAccount.job_id).where(
                        PrimingTaskAccount.job_id == job_id, PrimingTaskAccount.account_id == item.account_id,
                        PrimingTaskAccount.control == "active").exists(),
                ).values(status="running", reason=None, updated_at=utc_now()))
                if not claimed.rowcount:
                    continue
                state.last_start_at, state.block, state.retry_at = now, None, None
                state.next_at = None
                item.data = {**item.data, "started_at": iso(now)}
                await note(db, job_id, "action_started", item.id, account_id=account_id,
                           recipient=item.data["recipient"])
                launch.append((item.id, account_id))
            status = "running" if inflight or launch else "waiting"
            await self.set_status(db, job_id, status)
            await db.commit()
        for item_id, account_id in launch:
            inflight[item_id] = (account_id, asyncio.create_task(self.execute(job_id, item_id, account_id, real)))
        if next_due is None:
            return POLL
        return max(0.0, min(POLL, (next_due - now).total_seconds()))

    async def real_block(self, db, item):
        reason = await block_reason(db, item.account_id, item.id)
        if reason:
            return reason
        record = await db.get(PrimingRecipient, item.data.get("recipient_record_id"))
        if record is not None and record.account_id:
            other = await block_reason(db, record.account_id, item.id)
            if other == "account_busy":
                return "account_busy"
        return None

    @staticmethod
    async def retry_at(db, account_id):
        return await db.scalar(select(func.max(CoordinatorRestriction.retry_at)).where(
            CoordinatorRestriction.scope == "account", CoordinatorRestriction.subject_id == account_id))

    async def cancel_pending(self, db, job_id, account_id=None, reason="cancelled"):
        statement = update(AccountOperationItem).where(
            AccountOperationItem.job_id == job_id, AccountOperationItem.status == "pending")
        if account_id is not None:
            statement = statement.where(AccountOperationItem.account_id == account_id)
        await db.execute(statement.values(status="skipped", reason=reason, updated_at=utc_now()))

    async def finish(self, db, job, allowed=("queued", "running", "waiting")):
        counts = dict((await db.execute(select(AccountOperationItem.status, func.count()).where(
            AccountOperationItem.job_id == job.id).group_by(AccountOperationItem.status))).all())
        total = sum(counts.values())
        if counts.get("restore_required") or counts.get("needs_reconcile"):
            status = "recovery_required"
        elif counts.get("done", 0) == total:
            status = "completed"
        elif not counts.get("done"):
            status = "failed"
        else:
            status = "partially_completed"
        if await self.set_status(db, job.id, status, allowed=allowed):
            await note(db, job.id, "finished", level="success" if status == "completed" else "warning",
                       status=status, counts=counts)

    async def execute(self, job_id, item_id, account_id, real):
        from telegram_service import DialogSyncError
        try:
            if real:
                await self.execute_real(job_id, item_id)
            else:
                await self.clock.sleep(SIM_ACTION_SECONDS)
                steps = {key: priming.step("simulated") for key in priming.STEPS if key != "push"}
                steps["push"] = priming.step("not_checked")
                await self.save(job_id, item_id, "done", None, steps=steps, simulation=True,
                                finished_at=iso(self.clock.now()))
        except asyncio.CancelledError:
            raise
        except DialogSyncError as error:
            async with self.sessions() as db:
                item = await db.get(AccountOperationItem, item_id)
                state = await db.get(PrimingTaskAccount, (job_id, account_id))
                if error.category == "rate_limit":
                    retry = await record_flood(db, account_id, error.retry_after)
                    state.control, state.block, state.retry_at = "paused", "flood_wait", retry
                    if item.status == "running":
                        item.status, item.reason = "pending", "flood_wait"
                    await note(db, job_id, "flood_wait", item_id, account_id=account_id, level="warning",
                               category="flood_wait", seconds=error.retry_after)
                else:
                    reason = {"unauthorized": "account_unauthorized", "timeout": "timeout"}.get(
                        error.category, "telegram_unavailable")
                    if error.category == "unauthorized":
                        state.control, state.block = "paused", reason
                    if item.status == "running":
                        item.status, item.reason = ("pending", reason) if error.category == "unauthorized" \
                            else ("failed", reason)
                    await note(db, job_id, "action_failed", item_id, account_id=account_id, level="error",
                               category=reason, recipient=item.data.get("recipient"))
                item.updated_at = utc_now()
                await db.commit()
        except Exception:  # noqa: BLE001 — у журнал не потрапляють тексти й секрети
            logger.exception("Помилка праймінгу, завдання %s", job_id)
            async with self.sessions() as db:
                item = await db.get(AccountOperationItem, item_id)
                if item.status == "running":
                    item.status, item.reason, item.updated_at = "failed", "error", utc_now()
                await note(db, job_id, "action_failed", item_id, account_id=account_id, level="error",
                           category=item.reason or "error", recipient=item.data.get("recipient"))
                await db.commit()
        finally:
            self.wake(job_id)

    async def save(self, job_id, item_id, status=None, reason=None, **data):
        async with self.sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            if status:
                item.status, item.reason = status, reason
            item.data = {**(item.data or {}), **data}
            item.updated_at = utc_now()
            if status and status != "running":
                level = {"done": "success", "skipped": "skipped", "pending": "warning"}.get(status, "error")
                kind = {"done": "action_done", "skipped": "action_skipped", "pending": "action_postponed"}.get(
                    status, "action_failed")
                await note(db, job_id, kind, item_id, account_id=item.account_id, recipient=item.data.get("recipient"),
                           level=level, category=reason, status=status)
            await db.commit()

    async def own_id(self, account_id, phone):
        if account_id not in self.own_ids:
            self.own_ids[account_id] = (await self.adapter.read_own_profile(phone)).user_id
        return self.own_ids[account_id]

    async def execute_real(self, job_id, item_id):
        async with self.sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            data = dict(item.data)
            sender = await db.get(TelegramAccount, item.account_id)
            record = await db.get(PrimingRecipient, data["recipient_record_id"])
            linked = await db.get(TelegramAccount, record.account_id) if record and record.account_id else None
            blocked = await db.scalar(select(antispam_blocked(item.account_id)))
        if record is None or record.revoked_at is not None:
            await self.save(job_id, item_id, "skipped", "verification_revoked")
            return
        if record.username != data["recipient"]:
            await self.save(job_id, item_id, "skipped", "verification_changed")
            return
        if blocked:
            await self.pause_account(job_id, item.account_id, "sender_antispam")
            await self.save(job_id, item_id, "pending", "sender_antispam")
            return
        sender_uid = await self.own_id(sender.id, sender.phone)
        if sender_uid == record.telegram_user_id:
            await self.save(job_id, item_id, "skipped", "same_account")
            return
        async with self.sessions() as db:
            uid_path = func.json_extract(AccountOperationItem.data, "$.recipient_user_id")
            tested = await db.scalar(select(AccountOperationItem.id).join(AccountOperationJob).where(
                AccountOperationJob.module == MODULE, AccountOperationItem.account_id == sender.id,
                uid_path == record.telegram_user_id, AccountOperationItem.id != item_id,
                AccountOperationItem.status.in_(("done", "restore_required"))).limit(1))
        if tested:
            await self.save(job_id, item_id, "skipped", "already_tested")
            return
        recipient_phone = linked.phone if linked is not None and linked.status == "connected" else None
        try:
            sender_side = await self.adapter.read_sender_state(sender.phone, record.username, record.telegram_user_id)
        except self.adapter.PeerUnavailable as error:
            # peer_mismatch: username тепер належить іншому користувачу — підтвердження не переноситься.
            # Неіснуючий username пропускається з причиною, решта завдання триває.
            await self.save(job_id, item_id, "skipped" if error.reason == "peer_not_found" else "failed", error.reason)
            return
        before = await self.adapter.observe_pair(recipient_phone, sender_uid) if recipient_phone else None
        pre = {"recipient_username": record.username, "recipient_user_id": record.telegram_user_id,
               "sender_user_id": sender_uid, "before": before}
        reason = priming.skip_reason({"sender_side": sender_side, "recipient_side": before})
        await self.save(job_id, item_id, recipient_user_id=record.telegram_user_id, precheck={
            key: value for key, value in pre.items() if key != "before"}, sender_side=sender_side,
            recipient_observed=bool(recipient_phone))
        if reason:
            await self.save(job_id, item_id, "skipped", reason)
            return

        async def store(status=None, reason=None, **values):
            await self.save(job_id, item_id, status, reason, **values,
                            **({"finished_at": iso(self.clock.now())} if status else {}))

        async def note_event(kind, **detail):
            async with self.sessions() as db:
                await note(db, job_id, kind, item_id, account_id=sender.id, recipient=record.username, **detail)
                await db.commit()

        await priming.timer_test(self.adapter, sender.phone, recipient_phone, pre, store, note_event,
                                 sleep=self.clock.sleep)
        async with self.sessions() as db:
            reason = (await db.get(AccountOperationItem, item_id)).reason
        if reason == "peer_flood":
            # PeerFlood — обмеження акаунта: решта його дій чекає рішення оператора, не переходить до інших.
            await self.pause_account(job_id, sender.id, "peer_flood")

    async def pause_account(self, job_id, account_id, block):
        async with self.sessions() as db:
            state = await db.get(PrimingTaskAccount, (job_id, account_id))
            state.control, state.block = "paused", block
            await note(db, job_id, "account_paused", account_id=account_id, level="warning", category=block)
            await db.commit()


async def recover_priming(db, job):
    """Після перезапуску: симуляцію можна продовжити (дія повториться безпечно); реальна дія з невідомим
    результатом не повторюється — завдання чекає звірки таймера."""
    running = list(await db.scalars(select(AccountOperationItem).where(
        AccountOperationItem.job_id == job.id, AccountOperationItem.status == "running")))
    real = job.payload.get("mode") == "real"
    for item in running:
        item.status, item.reason, item.updated_at = ("needs_reconcile" if real else "pending"), "restart", utc_now()
    if job.status == "stopping":
        await db.execute(update(AccountOperationItem).where(
            AccountOperationItem.job_id == job.id, AccountOperationItem.status == "pending").values(
            status="skipped", reason="cancelled", updated_at=utc_now()))
        job.status, job.finished_at = "cancelled", utc_now()
    else:
        job.status = "recovery_required" if real and running else "paused"
    job.reason, job.updated_at = "restart", utc_now()
    await note(db, job.id, "interrupted", level="warning", category="restart", items=len(running))


# ---------------------------------------------------------------- подання

def confirmation(item):
    steps = (item.data or {}).get("steps") or {}
    state = (steps.get("enable_confirmed") or {}).get("state")
    return state or ("pending" if item.status in ("pending", "running") else None)


def account_status(state, items, job, now):
    remaining = sum(item.status in ("pending", "running") for item in items)
    errors = sum(item.status in ERROR_ITEMS for item in items)
    done = sum(item.status == "done" for item in items)
    if any(item.status == "running" for item in items):
        return "running"
    if state.control == "stopped":
        return "stopped"
    if not remaining:
        return "error" if errors and not done else "completed"
    if state.block in RESTRICTED:
        return "restricted"
    if state.block in UNAVAILABLE:
        return "unavailable"
    if state.control == "paused" or job.status in ("paused", "recovery_required"):
        return "paused"
    if state.block == "account_busy":
        return "waiting"
    if state.next_at and state.next_at > now:
        return "waiting" if state.last_start_at else "pending_start"
    return "ready"


async def task_view(db, scheduler, job, *, detail=True):
    now = scheduler.clock.now()
    items = list(await db.scalars(select(AccountOperationItem).where(
        AccountOperationItem.job_id == job.id).order_by(AccountOperationItem.position)))
    total = len(items)
    counts = {}
    for item in items:
        counts[item.status] = counts.get(item.status, 0) + 1
    done = counts.get("done", 0)
    errors = sum(counts.get(status, 0) for status in ERROR_ITEMS)
    skipped = counts.get("skipped", 0)
    remaining = counts.get("pending", 0) + counts.get("running", 0)
    confirmed = sum(confirmation(item) == "yes" for item in items)
    config = job.payload.get("config", {})
    end = job.finished_at or job.updated_at
    elapsed = ((end if job.status in FINISHED else scheduler.clock.now()) - job.started_at).total_seconds() \
        if job.started_at else 0
    view = {
        "id": job.id, "title": job.title, "status": job.status, "reason": job.reason, "mode": job.payload["mode"],
        "created_at": iso(job.created_at), "started_at": iso(job.started_at), "finished_at": iso(job.finished_at),
        "active": scheduler.running(job.id), "senders": len(job.payload.get("senders", [])),
        "counts": {"total": total, "done": done, "errors": errors, "skipped": skipped, "remaining": remaining,
                   "confirmed": confirmed, "by_status": counts},
        "progress": round((total - remaining) / total * 100) if total else 0,
        "elapsed_seconds": max(0, int(elapsed)), "planned_end": job.payload.get("planned_end"),
        "config": {key: config.get(key) for key in ("timezone", "all_day", "work_start", "work_end", "days",
                                                     "concurrency", "start_gap_seconds", "action_gap_seconds")},
    }
    if not detail:
        return view
    states = list(await db.scalars(select(PrimingTaskAccount).where(
        PrimingTaskAccount.job_id == job.id).order_by(PrimingTaskAccount.position)))
    by_account = {}
    for item in items:
        by_account.setdefault(item.account_id, []).append(item)
    names = job.payload.get("names", {})
    accounts, next_times = [], []
    for state in states:
        own = by_account.get(state.account_id, [])
        status = account_status(state, own, job, now)
        if state.next_at and status in ("waiting", "pending_start", "ready"):
            next_times.append(state.next_at)
        running = next((item for item in own if item.status == "running"), None)
        accounts.append({
            "account_id": state.account_id, "name": names.get(str(state.account_id), f"#{state.account_id}"),
            "status": status, "control": state.control, "block": state.block, "retry_at": iso(state.retry_at),
            "assigned": len(own), "done": sum(item.status == "done" for item in own),
            "remaining": sum(item.status in ("pending", "running") for item in own),
            "errors": sum(item.status in ERROR_ITEMS for item in own),
            "skipped": sum(item.status == "skipped" for item in own),
            "next_at": iso(state.next_at) if status in ("waiting", "pending_start", "ready") else None,
            "last_start_at": iso(state.last_start_at), "current": running.data["recipient"] if running else None,
        })
    view["accounts"] = accounts
    view["next_at"] = iso(min(next_times)) if next_times else None
    view["now"] = iso(now)
    return view


def result_row(item, job, number):
    data = item.data or {}
    steps = data.get("steps") or {}
    return {
        "number": number, "item_id": item.id, "job_id": job.id, "task": job.title, "mode": job.payload["mode"],
        "recipient": data.get("recipient"), "sender_id": item.account_id,
        "sender": job.payload.get("names", {}).get(str(item.account_id), f"#{item.account_id}"),
        "planned_at": data.get("planned_at"), "actual_at": data.get("finished_at"),
        "status": item.status, "reason": item.reason, "reason_text": REASONS.get(item.reason) if item.reason else None,
        "confirmation": confirmation(item), "restored": (steps.get("timer_restored") or {}).get("state"),
        "steps": {key: (value or {}).get("state") for key, value in steps.items()},
        "recipient_observed": data.get("recipient_observed"), "action": data.get("action"),
    }


def matches(row, kind):
    if kind == "success":
        return row["status"] == "done"
    if kind == "confirmed":
        return row["confirmation"] == "yes"
    if kind == "unconfirmed":
        return row["status"] == "done" and row["confirmation"] != "yes"
    if kind == "errors":
        return row["status"] in ERROR_ITEMS
    if kind == "skipped":
        return row["status"] == "skipped"
    if kind == "pending":
        return row["status"] in ("pending", "running")
    if kind == "simulation":
        return row["mode"] == "simulation"
    return True


EVENT_TEXT = {
    "started": "Завдання запущено", "action_started": "Дію розпочато", "action_done": "Дію виконано",
    "action_failed": "Помилка дії", "action_skipped": "Дію пропущено", "action_postponed": "Дію відкладено",
    "account_paused": "Акаунт призупинено", "account_resumed": "Акаунт продовжено", "account_stopped": "Акаунт зупинено",
    "account_blocked": "Акаунт недоступний", "flood_wait": "Обмеження Telegram", "paused": "Завдання призупинено",
    "resumed": "Завдання продовжено", "stop_requested": "Запит на зупинку", "cancelled": "Завдання зупинено",
    "finished": "Завдання завершено", "interrupted": "Перервано перезапуском", "reconciled": "Звірка таймера",
}
LEVEL_TEXT = {"success": "Успіх", "warning": "Попередження", "error": "Помилка", "info": "Інформація",
              "muted": "Службове"}
CONFIRM_TEXT = {"yes": "Підтверджено", "no": "Не підтверджено", "not_checked": "Не перевірено",
                "simulated": "Симуляція", "pending": "Очікує"}
STATUS_TEXT = {"done": "Виконано", "failed": "Помилка", "skipped": "Пропущено", "pending": "Очікує",
               "running": "Виконується", "restore_required": "Потрібне відновлення таймера",
               "needs_reconcile": "Потрібна звірка"}


def task_config_from(job):
    """Налаштування завдання для чернетки-копії. Режим не копіюється: чернетка лише описує налаштування, а режим
    задається явно в момент запуску, тож копія старої симуляції не відновлює симуляцію."""
    config = dict(job.payload["config"])
    start, action = config.pop("start_gap_seconds", 60), config.pop("action_gap_seconds", 300)
    from priming_schedule import seconds_hms
    return {**{key: config.get(key) for key in ("timezone", "all_day", "work_start", "work_end", "days",
                                                 "concurrency")},
            "name": job.title, "sender_ids": job.payload.get("senders", []),
            "recipients_text": "\n".join(f"@{name}" for name in job.payload.get("recipients", [])),
            "start_gap": seconds_hms(start), "action_gap": seconds_hms(action)}


# ---------------------------------------------------------------- маршрути

def priming_batch_router(get_db, runner, adapter=None, bot=None, clock=None, allow_simulation=None):
    if adapter is None:
        import telegram_account_ops as adapter
    if allow_simulation is None:
        allow_simulation = os.getenv("PRIMING_ALLOW_SIMULATION") == "1"
    bot = bot or priming_verify
    router = APIRouter(prefix="/api/priming")
    DB = Annotated[AsyncSession, Depends(get_db)]
    scheduler = PrimingScheduler(runner.sessions, runner, adapter, clock)
    router.scheduler = scheduler

    async def required_task(db, job_id):
        job = await db.get(AccountOperationJob, job_id)
        if job is None or job.module != MODULE:
            raise HTTPException(404, "Завдання не знайдено")
        return job

    async def next_name(db):
        count = await db.scalar(select(func.count()).select_from(AccountOperationJob).where(
            AccountOperationJob.module == MODULE))
        drafts = await db.scalar(select(func.count()).select_from(PrimingDraft))
        return f"Праймінг №{max(count, drafts) + 1}"

    @router.get("/batch/info")
    async def info(db: DB):
        settings = bot.config()
        return {"max_recipients": MAX_RECIPIENTS, "max_concurrency": MAX_CONCURRENCY,
                "max_real_concurrency": MAX_REAL_CONCURRENCY, "real_min_action_gap": REAL_MIN_ACTION_GAP,
                "bot_configured": settings is not None, "bot_username": settings["username"] if settings else None,
                "ttl_supported": adapter.ttl_supported(), "next_name": await next_name(db),
                "simulation_enabled": allow_simulation, "contract": CONTRACT,
                "reasons": REASONS, "errors": RECIPIENT_ERRORS, "steps": priming.STEP_LABELS,
                "restore_action": priming.RESTORE_ACTION}

    # ---------------- відправники

    @router.get("/batch/accounts")
    async def accounts(db: DB):
        now = utc_now()
        folders = dict((await db.execute(select(TelegramAccountFolderMember.account_id,
                                                TelegramAccountFolder.name).join(
            TelegramAccountFolder, TelegramAccountFolder.id == TelegramAccountFolderMember.folder_id))).all())
        folder_ids = dict((await db.execute(select(TelegramAccountFolderMember.account_id,
                                                   TelegramAccountFolderMember.folder_id))).all())
        availability = dict((await db.execute(select(TelegramAccountAvailability.account_id,
                                                     TelegramAccountAvailability.state))).all())
        workload = dict((await db.execute(select(AccountOperationItem.account_id, func.count()).where(
            AccountOperationItem.status.in_(("pending", "running")), AccountOperationItem.account_id.is_not(None),
        ).group_by(AccountOperationItem.account_id))).all())
        tasks = dict((await db.execute(select(CoordinatorTask.account_id, func.count()).where(
            CoordinatorTask.status.in_(("running", "pending")), CoordinatorTask.account_id.is_not(None),
        ).group_by(CoordinatorTask.account_id))).all())
        rows = []
        for account in await db.scalars(select(TelegramAccount).order_by(TelegramAccount.id)):
            restricted = await db.scalar(select(account_restricted(account.id, now)))
            antispam = await db.scalar(select(antispam_blocked(account.id)))
            connected = account.status == "connected" and account.enabled
            rows.append({
                "id": account.id, "name": account.name, "username": account.username,
                "folder": folders.get(account.id), "folder_id": folder_ids.get(account.id),
                "connected": account.status == "connected", "enabled": account.enabled,
                "availability": availability.get(account.id, "unknown"),
                "workload": workload.get(account.id, 0) + tasks.get(account.id, 0),
                "restriction": "antispam" if antispam else "flood_wait" if restricted else None,
                "eligible": bool(connected and not antispam and not restricted),
            })
        return rows

    @router.post("/batch/accounts/select")
    async def select_accounts(data: SelectInput, db: DB):
        """Вибір без мовчазних замін: усі / за папкою / рівно перші N за поточним фільтром."""
        rows = await accounts(db)
        query = data.query.strip().lower()
        if query:
            rows = [row for row in rows if query in f"{row['name']} {row['username'] or ''} {row['id']}".lower()]
        if data.only_available:
            rows = [row for row in rows if row["eligible"]]
        if data.mode == "folder":
            if data.folder_id is None:
                raise HTTPException(422, "Виберіть папку")
            rows = [row for row in rows if row["folder_id"] == data.folder_id]
        if data.mode == "first":
            if data.count is None:
                raise HTTPException(422, "Вкажіть кількість акаунтів")
            if data.count > len(rows):
                raise HTTPException(422, f"Доступно лише {len(rows)} акаунтів за цим фільтром")
            rows = rows[:data.count]
        return {"ids": [row["id"] for row in rows], "count": len(rows)}

    # ---------------- отримувачі й підтвердження

    @router.post("/batch/recipients/parse")
    async def parse(data: ParseInput, db: DB):
        """Розбір списку (зокрема з TXT у UTF-8) без звернень до Telegram."""
        parsed = parse_recipients(data.text)
        verified = await recipient_records(db, parsed["usernames"])
        return {**parsed, "verified": [name for name in parsed["usernames"] if name in verified],
                "items": [{**item, "error_text": RECIPIENT_ERRORS.get(item["error"])} for item in parsed["items"]]}

    def recipient_view(row):
        return {"id": row.id, "telegram_user_id": row.telegram_user_id, "username": row.username,
                "label": row.label, "method": row.method, "account_id": row.account_id,
                "verified_at": iso(row.verified_at), "revoked_at": iso(row.revoked_at),
                "active": row.revoked_at is None and row.username is not None}

    @router.get("/batch/recipients")
    async def recipients(db: DB):
        rows = await db.scalars(select(PrimingRecipient).order_by(PrimingRecipient.verified_at.desc()))
        return [recipient_view(row) for row in rows]

    remember = remember_recipient

    async def adopt_owned(db, owned):
        """Автоматичне підтвердження власних підключених акаунтів-отримувачів перед запуском: Telegram ID і
        username читаються з авторизованої сесії самого акаунта (лише читання). Якщо username у Telegram інший,
        отримувач лишається непідтвердженим, а збережений username акаунта оновлюється."""
        targets = [(name, row.id, row.phone, row.name) for name, row in owned.items()]
        await db.rollback()  # без відкритої транзакції SQLite під час звернень до Telegram
        for name, account_id, phone, label in targets:
            try:
                profile = await adapter.read_own_profile(phone)
            except Exception:  # noqa: BLE001 — недоступна сесія: отримувач лишається непідтвердженим
                continue
            account = await db.get(TelegramAccount, account_id)
            if account is None or account.phone != phone:
                continue
            account.username = profile.username
            if (profile.username or "").lower() == name:
                await remember_recipient(db, profile.user_id, profile.username, "account", label, account_id,
                                         reactivate=False)
            await db.commit()

    @router.post("/batch/recipients/accounts")
    async def verify_accounts(data: AccountsInput, db: DB):
        """Власні підключені акаунти GramGPT як отримувачі: Telegram ID читається з їхньої сесії (лише читання)."""
        results = []
        for account in await db.scalars(select(TelegramAccount).where(TelegramAccount.id.in_(data.account_ids))):
            if not account.enabled or account.status != "connected":
                results.append({"account_id": account.id, "result": "disconnected"})
                continue
            try:
                profile = await adapter.read_own_profile(account.phone)
            except Exception:  # noqa: BLE001
                results.append({"account_id": account.id, "result": "unavailable"})
                continue
            if not profile.username:
                results.append({"account_id": account.id, "result": "recipient_no_username"})
                continue
            row = await remember(db, profile.user_id, profile.username, "account", account.name, account.id)
            results.append({"account_id": account.id, "result": "verified", "username": row.username})
        await db.commit()
        return {"results": results}

    @router.post("/batch/recipients/tokens", status_code=201)
    async def create_token(data: TokenInput, db: DB):
        """Разове посилання для підтвердження через бота. Токен показується лише один раз."""
        settings = bot.config()
        if settings is None:
            raise HTTPException(409, "Бот перевірки не налаштовано: задайте PRIMING_VERIFY_BOT_TOKEN і "
                                     "PRIMING_VERIFY_BOT_USERNAME у середовищі запуску GramGPT")
        username, error = normalize_username(data.username)
        if error or not username:
            raise HTTPException(422, RECIPIENT_ERRORS.get(error, "Некоректний username"))
        token = secrets.token_urlsafe(18)
        now = utc_now()
        db.add(PrimingVerificationToken(token_hash=hashlib.sha256(token.encode()).hexdigest(), username=username,
                                        created_at=now, expires_at=now + TOKEN_TTL))
        await db.commit()
        return {"username": username, "link": f"https://t.me/{settings['username']}?start={token}",
                "expires_at": iso(now + TOKEN_TTL)}

    @router.post("/batch/recipients/tokens/batch", status_code=201)
    async def create_tokens(data: TokenBatchInput, db: DB):
        """Разові посилання підтвердження для всього списку. Уже підтверджені й некоректні username
        пропускаються; згоду фіксує лише сам отримувач через бота, і вона зберігається для наступних запусків."""
        settings = bot.config()
        if settings is None:
            raise HTTPException(409, "Бот перевірки не налаштовано: задайте PRIMING_VERIFY_BOT_TOKEN і "
                                     "PRIMING_VERIFY_BOT_USERNAME у середовищі запуску GramGPT")
        names, skipped = [], []
        for raw in data.usernames:
            username, error = normalize_username(raw)
            if error or not username:
                skipped.append({"username": raw[:64], "reason": "invalid"})
            elif username not in names:
                names.append(username)
        verified = await recipient_records(db, names)
        now, links = utc_now(), []
        for username in names:
            if username in verified:
                skipped.append({"username": username, "reason": "verified"})
                continue
            token = secrets.token_urlsafe(18)
            db.add(PrimingVerificationToken(token_hash=hashlib.sha256(token.encode()).hexdigest(), username=username,
                                            created_at=now, expires_at=now + TOKEN_TTL))
            links.append({"username": username, "link": f"https://t.me/{settings['username']}?start={token}"})
        await db.commit()
        return {"links": links, "skipped": skipped, "expires_at": iso(now + TOKEN_TTL)}

    @router.post("/batch/recipients/tokens/check")
    async def check_tokens(db: DB):
        """Читає нові звернення до бота й підтверджує лише збіг токена, username і Telegram ID."""
        state = await db.get(PrimingBotState, 1)
        if state is None:
            state = PrimingBotState(id=1, update_offset=0)
            db.add(state)
        try:
            rows = await bot.updates(state.update_offset)
        except priming_verify.BotUnavailable as error:
            raise HTTPException(409 if error.reason == "not_configured" else 503, {
                "not_configured": "Бот перевірки не налаштовано", "network": "Бот перевірки недоступний",
                "rejected": "Telegram відхилив запит бота перевірки"}.get(error.reason, "Бот недоступний")) from None
        now, results = utc_now(), []
        for row in rows:
            state.update_offset = max(state.update_offset, row["update_id"] + 1)
            text = row["text"].strip()
            if not text.startswith("/start ") or not row["private"] or row["is_bot"] or not row["user_id"]:
                continue
            digest = hashlib.sha256(text.split(" ", 1)[1].strip().encode()).hexdigest()
            token = await db.scalar(select(PrimingVerificationToken).where(
                PrimingVerificationToken.token_hash == digest))
            if token is None or token.used_at is not None:
                continue
            token.used_at, token.telegram_user_id = now, row["user_id"]
            if token.expires_at < now:
                token.result = "expired"
            elif (row["username"] or "").lower() != token.username:
                token.result = "username_mismatch"
            else:
                await remember(db, row["user_id"], row["username"], "bot", None)
                token.result = "verified"
            results.append({"username": token.username, "result": token.result})
        await db.commit()
        return {"results": results}

    @router.post("/batch/recipients/{recipient_id}/revoke")
    async def revoke(recipient_id: int, db: DB):
        row = await db.get(PrimingRecipient, recipient_id)
        if row is None:
            raise HTTPException(404, "Підтвердження не знайдено")
        row.revoked_at = utc_now()
        await db.commit()
        return recipient_view(row)

    @router.delete("/batch/recipients/{recipient_id}", status_code=204)
    async def delete_recipient(recipient_id: int, db: DB):
        row = await db.get(PrimingRecipient, recipient_id)
        if row is None:
            raise HTTPException(404, "Підтвердження не знайдено")
        await db.delete(row)
        await db.commit()
        return Response(status_code=204)

    # ---------------- чернетки

    def draft_view(row, full=True):
        view = {"id": row.id, "name": row.name, "created_at": iso(row.created_at), "updated_at": iso(row.updated_at),
                "has_previous": row.previous is not None}
        # Старі чернетки могли зберегти `mode`; режим не відновлюється з чернетки ніколи.
        config = {key: value for key, value in (row.config or {}).items() if key != "mode"}
        return {**view, "config": config} if full else view

    @router.get("/drafts")
    async def drafts(db: DB):
        return [draft_view(row, full=False) for row in await db.scalars(
            select(PrimingDraft).order_by(PrimingDraft.updated_at.desc()))]

    @router.post("/drafts", status_code=201)
    async def create_draft(data: DraftInput, db: DB):
        now = utc_now()
        row = PrimingDraft(name=data.name.strip(), config=data.config, checkpoint=data.config, created_at=now,
                           updated_at=now)
        db.add(row)
        await db.commit()
        return draft_view(row)

    async def required_draft(db, draft_id):
        row = await db.get(PrimingDraft, draft_id)
        if row is None:
            raise HTTPException(404, "Чернетку не знайдено")
        return row

    @router.get("/drafts/{draft_id}")
    async def get_draft(draft_id: int, db: DB):
        return draft_view(await required_draft(db, draft_id))

    @router.put("/drafts/{draft_id}")
    async def update_draft(draft_id: int, data: DraftPatch, db: DB):
        row = await required_draft(db, draft_id)
        if data.name is not None:
            row.name = data.name.strip()
        if data.config is not None:
            if not data.autosave and row.checkpoint is not None and data.config != row.checkpoint:
                row.previous = row.checkpoint
            row.config = data.config
            if not data.autosave:
                row.checkpoint = data.config
        row.updated_at = utc_now()
        await db.commit()
        return draft_view(row)

    @router.post("/drafts/{draft_id}/restore-previous")
    async def restore_previous(draft_id: int, db: DB):
        row = await required_draft(db, draft_id)
        if row.previous is None:
            raise HTTPException(409, "Попередньої конфігурації немає")
        row.config, row.checkpoint, row.previous = row.previous, row.previous, row.checkpoint
        row.updated_at = utc_now()
        await db.commit()
        return draft_view(row)

    @router.post("/drafts/{draft_id}/duplicate", status_code=201)
    async def duplicate_draft(draft_id: int, db: DB):
        row = await required_draft(db, draft_id)
        now = utc_now()
        copy = PrimingDraft(name=f"{row.name} (копія)"[:120], config=dict(row.config), checkpoint=dict(row.config),
                            created_at=now, updated_at=now)
        db.add(copy)
        await db.commit()
        return draft_view(copy)

    @router.delete("/drafts/{draft_id}", status_code=204)
    async def delete_draft(draft_id: int, db: DB):
        await db.delete(await required_draft(db, draft_id))
        await db.commit()
        return Response(status_code=204)

    # ---------------- розклад і запуск

    @router.post("/plan")
    async def plan(config: TaskConfig, db: DB):
        """Попередній розклад і перевірка. Жодних звернень до Telegram."""
        view = evaluation_view(await evaluate(db, config, scheduler.clock.now(), adapter))
        if config.mode == "simulation" and not allow_simulation:
            view["errors"].insert(0, {"code": "simulation_disabled", "text": MESSAGES["simulation_disabled"]})
        return view

    @router.post("/tasks", status_code=201)
    async def start(data: StartInput, db: DB):
        config = data.config
        if data.contract is not None and data.contract != CONTRACT:
            raise HTTPException(409, {"errors": [{"code": "contract_mismatch", "text": MESSAGES["contract_mismatch"]}],
                                      "unverified": []})
        if "mode" not in config.model_fields_set:
            # Без явного режиму завдання не створюється: жодних мовчазних підстановок ні симуляції, ні реального режиму.
            raise HTTPException(422, {"errors": [{"code": "mode_missing", "text": MESSAGES["mode_missing"]}],
                                      "unverified": []})
        if config.mode == "simulation" and not allow_simulation:
            raise HTTPException(422, {"errors": [{"code": "simulation_disabled",
                                                  "text": MESSAGES["simulation_disabled"]}], "unverified": []})
        result = await evaluate(db, config, scheduler.clock.now(), adapter)
        if result["owned"] and not result["errors"]:
            # Один клік «Запустити»: власні акаунти-отримувачі підтверджуються автоматично, без окремого вікна.
            await adopt_owned(db, result["owned"])
            result = await evaluate(db, config, scheduler.clock.now(), adapter)
        if result["errors"]:
            status = 403 if "unverified" in result["errors"] else 409 if "conflict" in result["errors"] else 422
            raise HTTPException(status, {"errors": [{"code": code, "text": MESSAGES[code]}
                                                    for code in result["errors"]],
                                         "unverified": result["unverified"][:50]})
        real = config.mode == "real"
        if real and result["owned"]:
            raise HTTPException(403, {"errors": [{"code": "unverified", "text": MESSAGES["unverified"]}],
                                      "unverified": sorted(result["owned"])[:50]})
        plan = result["preview"]["plan"]
        records = result["verified"]
        normalized = {**config.model_dump(exclude={"start_gap", "action_gap", "name", "sender_ids",
                                                   "recipients_text", "mode", "start_at"}),
                      "start_gap_seconds": result["start_gap"], "action_gap_seconds": result["action_gap"]}
        items = [(f"{row['sender']}:{row['recipient']}", row["sender"], {
            "sender_id": row["sender"], "recipient": row["recipient"], "index": row["index"],
            "planned_at": row["at"].isoformat(), "recipient_record_id": records[row["recipient"]].id
            if real else None}) for row in plan["actions"]]
        job, created = await create_job(
            db, MODULE, title=config.name.strip(), status="queued", request_key=data.request_key, items=items,
            payload={"mode": config.mode, "config": normalized, "senders": result["senders"],
                     "names": {str(key): value for key, value in result["names"].items()},
                     "recipients": plan_recipients(plan), "planned_end": iso(plan["end"]),
                     "unused": plan["unused"]})
        if created:
            for position, account_id in enumerate(result["senders"]):
                db.add(PrimingTaskAccount(job_id=job.id, account_id=account_id, position=position))
            await note(db, job.id, "started", level="info", mode=config.mode, items=len(items),
                       senders=len(result["senders"]))
            for name in (result["unverified"] if real else []):
                await note(db, job.id, "recipient_skipped", recipient=name, level="warning", category="unverified")
            await db.commit()
            scheduler.spawn(job.id)
        return await task_view(db, scheduler, job)

    def plan_recipients(plan):
        return list(dict.fromkeys(row["recipient"] for row in plan["actions"]))

    @router.get("/tasks")
    async def tasks(db: DB, limit: Annotated[int, Query(ge=1, le=200)] = 50):
        rows = await db.scalars(select(AccountOperationJob).where(AccountOperationJob.module == MODULE).order_by(
            AccountOperationJob.id.desc()).limit(limit))
        return [await task_view(db, scheduler, job, detail=False) for job in rows]

    @router.get("/tasks/active-count")
    async def active_count(db: DB):
        return {"active": await db.scalar(select(func.count()).select_from(AccountOperationJob).where(
            AccountOperationJob.module == MODULE,
            AccountOperationJob.status.in_(ACTIVE + ("paused", "recovery_required"))))}

    @router.get("/tasks/{job_id}")
    async def task(job_id: int, db: DB):
        return await task_view(db, scheduler, await required_task(db, job_id))

    @router.post("/tasks/{job_id}/pause")
    async def pause(job_id: int, db: DB):
        job = await required_task(db, job_id)
        if not await scheduler.set_status(db, job.id, "paused", allowed=("queued", "running", "waiting"),
                                          reason="operator"):
            raise HTTPException(409, "Призупинити можна лише активне завдання")
        await note(db, job.id, "paused", level="warning", category="operator")
        await db.commit()
        scheduler.wake(job.id)
        await db.refresh(job)
        return await task_view(db, scheduler, job)

    @router.post("/tasks/{job_id}/resume")
    async def resume(job_id: int, db: DB):
        job = await required_task(db, job_id)
        if job.status == "recovery_required" or await db.scalar(select(AccountOperationItem.id).where(
                AccountOperationItem.job_id == job.id, AccountOperationItem.status == "needs_reconcile").limit(1)):
            raise HTTPException(409, "Спершу виконайте звірку: результат перерваної дії невідомий")
        if not await scheduler.set_status(db, job.id, "running", allowed=("paused",)):
            raise HTTPException(409, "Продовжити можна лише призупинене завдання")
        await note(db, job.id, "resumed")
        await db.commit()
        scheduler.spawn(job.id)
        await db.refresh(job)
        return await task_view(db, scheduler, job)

    @router.post("/tasks/{job_id}/stop")
    async def stop(job_id: int, db: DB):
        job = await required_task(db, job_id)
        if job.status in FINISHED and job.status != "recovery_required":
            raise HTTPException(409, "Завдання вже завершено")
        if scheduler.running(job.id) and job.status in ACTIVE:
            await scheduler.set_status(db, job.id, "stopping", allowed=ACTIVE)
            await note(db, job.id, "stop_requested", level="warning")
        else:
            await scheduler.cancel_pending(db, job.id)
            await scheduler.set_status(db, job.id, "cancelled", allowed=CONTROLLABLE + ("recovery_required",
                                                                                         "stopping"))
            await note(db, job.id, "cancelled", level="warning")
        await db.commit()
        scheduler.wake(job.id)
        await db.refresh(job)
        return await task_view(db, scheduler, job)

    async def required_account(db, job, account_id):
        state = await db.get(PrimingTaskAccount, (job.id, account_id))
        if state is None:
            raise HTTPException(404, "Акаунт не бере участі в завданні")
        return state

    @router.post("/tasks/{job_id}/accounts/{account_id}/{action}")
    async def account_control(job_id: int, account_id: int, action: Literal["pause", "resume", "stop"], db: DB):
        """Керування одним відправником: інші акаунти завдання не зупиняються."""
        job = await required_task(db, job_id)
        if job.status in FINISHED:
            raise HTTPException(409, "Завдання вже завершено")
        state = await required_account(db, job, account_id)
        if state.control == "stopped":
            raise HTTPException(409, "Акаунт уже зупинено")
        if action == "pause":
            state.control = "paused"
        elif action == "resume":
            state.control = "active"
            if state.block in ("flood_wait", "peer_flood", "account_unauthorized", "sender_antispam"):
                state.block = None  # обмеження перевіряється знову перед наступною дією
        else:
            state.control = "stopped"
            await scheduler.cancel_pending(db, job.id, account_id, "account_stopped")
        await note(db, job.id, {"pause": "account_paused", "resume": "account_resumed", "stop": "account_stopped"}[
            action], account_id=account_id, level="warning" if action != "resume" else "info", category="operator")
        await db.commit()
        scheduler.wake(job.id)
        await db.refresh(job)
        return await task_view(db, scheduler, job)

    @router.post("/tasks/{job_id}/reconcile")
    async def reconcile(job_id: int, db: DB):
        """Звірка після збою: таймер повертається, лише якщо досі тестовий. Дія не повторюється."""
        job = await required_task(db, job_id)
        if scheduler.running(job.id):
            raise HTTPException(409, "Завдання ще виконується")
        items = list(await db.scalars(select(AccountOperationItem).where(
            AccountOperationItem.job_id == job.id,
            AccountOperationItem.status.in_(("needs_reconcile", "restore_required")))))
        if not items:
            raise HTTPException(409, "Звірка не потрібна")
        results = []
        for item in items:
            pre = item.data.get("precheck") or {}
            if not pre.get("recipient_username"):
                item.status, item.reason = "failed", "interrupted"
                results.append({"item_id": item.id, "result": "nothing_changed"})
                continue
            if reason := await block_reason(db, item.account_id):
                results.append({"item_id": item.id, "result": reason})
                continue
            sender = await db.get(TelegramAccount, item.account_id)
            outcome = await priming.restore_timer(adapter, sender.phone, pre["recipient_username"],
                                                  pre["recipient_user_id"])
            steps = {**(item.data.get("steps") or {}), "timer_restored": priming.step(
                "yes" if outcome == "restored" else "no")}
            if outcome == "restored":
                item.status = "done" if item.status == "restore_required" else "failed"
                item.reason = None if item.status == "done" else "interrupted_restored"
                item.data = {**item.data, "steps": steps, "changed": False, "action": None}
            else:
                item.status, item.reason = "restore_required", outcome
                item.data = {**item.data, "steps": steps, "action": priming.RESTORE_ACTION}
            item.updated_at = utc_now()
            await note(db, job.id, "reconciled", item.id, account_id=item.account_id,
                       recipient=item.data.get("recipient"), level="success" if outcome == "restored" else "error",
                       category=outcome)
            results.append({"item_id": item.id, "result": outcome})
        await db.flush()
        left = await db.scalar(select(func.count()).select_from(AccountOperationItem).where(
            AccountOperationItem.job_id == job.id,
            AccountOperationItem.status.in_(("needs_reconcile", "restore_required"))))
        pending = await db.scalar(select(func.count()).select_from(AccountOperationItem).where(
            AccountOperationItem.job_id == job.id, AccountOperationItem.status == "pending"))
        if not left:
            if pending:
                job.status, job.reason = "paused", "reconciled"
            else:
                await scheduler.finish(db, job, allowed=("recovery_required", "paused"))
        job.updated_at = utc_now()
        await db.commit()
        await db.refresh(job)
        return {"results": results, "task": await task_view(db, scheduler, job)}

    @router.post("/tasks/{job_id}/duplicate", status_code=201)
    async def duplicate_task(job_id: int, db: DB):
        """Копія завдання — неактивна чернетка; нічого не запускається."""
        job = await required_task(db, job_id)
        now = utc_now()
        settings = task_config_from(job)
        row = PrimingDraft(name=f"{job.title} (копія)"[:120], config=settings, checkpoint=settings, created_at=now,
                           updated_at=now)
        db.add(row)
        await db.commit()
        return draft_view(row)

    @router.delete("/tasks/{job_id}", status_code=204)
    async def delete_task(job_id: int, db: DB, confirm: bool = False):
        job = await required_task(db, job_id)
        if not confirm:
            raise HTTPException(422, "Підтвердьте видалення історії завдання")
        if scheduler.running(job.id) or job.status in ACTIVE + ("paused",):
            raise HTTPException(409, "Спершу зупиніть завдання")
        if job.status == "recovery_required":
            raise HTTPException(409, "Спершу виконайте звірку таймерів")
        for model in (AccountOperationEvent, AccountOperationItem, PrimingTaskAccount):
            await db.execute(delete(model).where(model.job_id == job.id))
        await db.delete(job)
        await db.commit()
        return Response(status_code=204)

    # ---------------- результати й журнал

    async def result_rows(db, task_id, kind, q, sort, descending):
        jobs = {job.id: job for job in await db.scalars(select(AccountOperationJob).where(
            AccountOperationJob.module == MODULE, *([AccountOperationJob.id == task_id] if task_id else [])
        ).order_by(AccountOperationJob.id.desc()).limit(1 if task_id else 50))}
        if task_id and not jobs:
            raise HTTPException(404, "Завдання не знайдено")
        items = await db.scalars(select(AccountOperationItem).where(
            AccountOperationItem.job_id.in_(list(jobs))).order_by(AccountOperationItem.job_id.desc(),
                                                                   AccountOperationItem.position))
        rows = [result_row(item, jobs[item.job_id], 0) for item in items]
        needle = q.strip().lstrip("@").lower()
        rows = [row for row in rows if matches(row, kind) and (not needle or needle in (row["recipient"] or ""))]
        keys = {"recipient": lambda row: row["recipient"] or "", "sender": lambda row: row["sender"],
                "planned": lambda row: row["planned_at"] or "", "actual": lambda row: row["actual_at"] or "",
                "status": lambda row: row["status"]}
        if sort in keys:
            rows.sort(key=keys[sort], reverse=descending)
        for number, row in enumerate(rows, 1):
            row["number"] = number
        return rows

    Sort = Literal["", "recipient", "sender", "planned", "actual", "status"]

    @router.get("/results")
    async def results(db: DB, task_id: int | None = None, kind: Literal[RESULT_FILTERS] = "all",  # type: ignore
                      q: Annotated[str, Query(max_length=64)] = "", sort: Sort = "",  # type: ignore
                      descending: bool = False, offset: Annotated[int, Query(ge=0)] = 0,
                      limit: Annotated[int, Query(ge=1, le=200)] = 50):
        rows = await result_rows(db, task_id, kind, q, sort, descending)
        return {"total": len(rows), "rows": rows[offset:offset + limit]}

    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

    @router.get("/results.csv")
    async def results_csv(db: DB, task_id: int | None = None, kind: Literal[RESULT_FILTERS] = "all",  # type: ignore
                          q: Annotated[str, Query(max_length=64)] = ""):
        rows = await result_rows(db, task_id, kind, q, "", False)
        buffer = io.StringIO()
        writer = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
        writer.writerow(["№", "Завдання", "Режим", "Отримувач", "Відправник", "Запланований час", "Фактичний час",
                         "Результат", "Підтвердження", "Відновлення таймера", "Причина помилки"])
        for row in rows:
            writer.writerow([row["number"], csv_cell(row["task"]),
                             "Симуляція" if row["mode"] == "simulation" else "Перевірка власних акаунтів",
                             csv_cell(row["recipient"]), csv_cell(row["sender"]), row["planned_at"] or "",
                             row["actual_at"] or "", STATUS_TEXT.get(row["status"], row["status"]),
                             CONFIRM_TEXT.get(row["confirmation"], "—"),
                             {"yes": "Так", "no": "Ні", "simulated": "Симуляція"}.get(row["restored"], "—"),
                             csv_cell(row["reason_text"] or "")])
        name = f"priming-results-{task_id or 'all'}.csv"
        return Response("\ufeff" + buffer.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={**headers, "Content-Disposition": f'attachment; filename="{name}"'})

    @router.get("/results.txt")
    async def results_txt(db: DB, task_id: int | None = None, kind: Literal[RESULT_FILTERS] = "all",  # type: ignore
                          q: Annotated[str, Query(max_length=64)] = ""):
        rows = await result_rows(db, task_id, kind, q, "", False)
        lines = [f"@{row['recipient']} — {STATUS_TEXT.get(row['status'], row['status'])}"
                 f" · {CONFIRM_TEXT.get(row['confirmation'], '—')}"
                 f"{' · ' + row['reason_text'] if row['reason_text'] else ''}" for row in rows]
        name = f"priming-results-{task_id or 'all'}.txt"
        return Response("\n".join(lines), media_type="text/plain; charset=utf-8",
                        headers={**headers, "Content-Disposition": f'attachment; filename="{name}"'})

    def event_query(task_id, account_id, kind, level, category, since, until):
        detail = AccountOperationEvent.detail
        query = select(AccountOperationEvent, AccountOperationJob.title).join(
            AccountOperationJob, AccountOperationJob.id == AccountOperationEvent.job_id).where(
            AccountOperationJob.module == MODULE)
        if task_id:
            query = query.where(AccountOperationEvent.job_id == task_id)
        if account_id:
            query = query.where(func.json_extract(detail, "$.account_id") == account_id)
        if kind:
            query = query.where(AccountOperationEvent.kind == kind)
        if level:
            query = query.where(func.json_extract(detail, "$.level") == level)
        if category:
            query = query.where(func.json_extract(detail, "$.category") == category)
        if since:
            query = query.where(AccountOperationEvent.at >= parse_instant(since))
        if until:
            query = query.where(AccountOperationEvent.at < parse_instant(until))
        return query

    def event_row(event, title, names):
        detail = dict(event.detail or {})
        account_id = detail.pop("account_id", None)
        return {"id": event.id, "at": iso(event.at), "task_id": event.job_id, "task": title, "kind": event.kind,
                "account_id": account_id, "account": names.get(account_id) if account_id else None,
                "recipient": detail.pop("recipient", None), "level": detail.pop("level", None) or "info",
                "category": detail.pop("category", None), "category_text": REASONS.get(detail.get("category") or ""),
                "detail": {key: value for key, value in detail.items() if key in (
                    "status", "seconds", "items", "mode", "senders", "period", "counts")}}

    async def account_names(db):
        return dict((await db.execute(select(TelegramAccount.id, TelegramAccount.name))).all())

    @router.get("/events")
    async def events(db: DB, task_id: int | None = None, account_id: int | None = None,
                     kind: Annotated[str, Query(max_length=40)] = "", level: Annotated[str, Query(max_length=16)] = "",
                     category: Annotated[str, Query(max_length=40)] = "", since: str = "", until: str = "",
                     offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=500)] = 200,
                     tail: bool = False):
        query = event_query(task_id, account_id, kind, level, category, since, until)
        total = await db.scalar(select(func.count()).select_from(query.subquery()))
        if tail:  # останні записи в хронологічному порядку (для автопрокручування журналу)
            offset = max(0, total - limit)
        names = await account_names(db)
        rows = (await db.execute(query.order_by(AccountOperationEvent.id).offset(offset).limit(limit))).all()
        kinds = list(await db.scalars(select(AccountOperationEvent.kind).join(AccountOperationJob).where(
            AccountOperationJob.module == MODULE).distinct()))
        return {"total": total, "rows": [event_row(event, title, names) for event, title in rows], "kinds": kinds}

    @router.get("/events.csv")
    async def events_csv(db: DB, task_id: int | None = None, account_id: int | None = None,
                         kind: Annotated[str, Query(max_length=40)] = "",
                         level: Annotated[str, Query(max_length=16)] = "",
                         category: Annotated[str, Query(max_length=40)] = "", since: str = "", until: str = ""):
        query = event_query(task_id, account_id, kind, level, category, since, until)
        names = await account_names(db)
        buffer = io.StringIO()
        writer = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
        writer.writerow(["Дата й час (UTC)", "Завдання", "Акаунт", "Отримувач", "Подія", "Статус", "Деталі"])
        for event, title in (await db.execute(query.order_by(AccountOperationEvent.id).limit(20000))).all():
            row = event_row(event, title, names)
            writer.writerow([row["at"], csv_cell(row["task"]), csv_cell(row["account"] or ""),
                             csv_cell(row["recipient"] or ""), EVENT_TEXT.get(row["kind"], row["kind"]),
                             LEVEL_TEXT.get(row["level"], row["level"]),
                             csv_cell(row["category_text"] or row["category"] or "")])
        return Response("\ufeff" + buffer.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={**headers, "Content-Disposition": 'attachment; filename="priming-log.csv"'})

    return router

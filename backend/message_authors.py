"""Парсер → Автори повідомлень.

Оператор вставляє посилання на групи. Акаунт перевіряє кожне джерело за публічним ім'ям (лише читання,
у групи не вступає), а враховуються лише ті, хто писав у групах, де акаунт уже є учасником.
Список учасників не вивантажується, тексти повідомлень і телефони не зберігаються.

- Доступ (акаунт — учасник групи, перевірено в Telegram) і дозвіл на обробку перевіряються окремо.
  Дозвіл: ``author_stats`` — лише агреговані лічильники; ``author_contacts`` — ще й публічні @username.
  Username зберігається лише для чатів із дозволом на контакти.
- Дедуплікація: повідомлення — первинним ключем (job_id, chat_id, message_id), люди — за Telegram user_id.
- Повна історія читається сторінками по 50 повідомлень без прихованих лімітів; якщо Telegram віддає
  історію не з початку, це показується з датою найранішого доступного повідомлення.
- Результати не передаються автоматично в розсилки чи праймінг. Участь у чаті не є згодою на звернення.
"""
import asyncio
import csv
import hashlib
import io
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy import case, func, literal, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from account_operations import (
    AccountOperationItem, AccountOperationJob, add_job_routes, create_job, job_view, record_event, set_item,
    utc_now,
)
from account_operations_models import MessageAuthorRecord, MessageAuthorSource
from chat_sync_service import write_source_permission
from models import TelegramAccount, TelegramChat, TelegramSourcePermission

PAGE, PAGE_PACE = 50, 1.5
CHECK_FRESH = timedelta(hours=24)
MAX_SOURCES = 500
GROUP_TYPES = ("group", "supergroup")
SKIP_KINDS = ("service", "anonymous", "channel", "deleted")
PERIODS = {"all": None, "24h": timedelta(days=1), "3d": timedelta(days=3), "7d": timedelta(days=7),
           "14d": timedelta(days=14), "30d": timedelta(days=30), "90d": timedelta(days=90), "custom": None}
USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}", re.ASCII)
LINK = re.compile(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(.*)", re.IGNORECASE)
SOURCE_LABELS = {
    "available": "Доступно", "not_member": "Акаунт не є учасником (у групи не вступаємо)",
    "not_group": "Це не група", "channel": "Це канал, а не група: авторів повідомлень немає",
    "not_found": "Не знайдено", "invalid": "Некоректне ім'я", "private": "Приватна або недоступна група",
    "invite": "Запрошувальні посилання не підтримуються", "unsupported": "Непідтримувана адреса",
    "error": "Не вдалося перевірити", "rate_limited": "Обмеження Telegram (FloodWait)",
}
HISTORY_LABELS = {
    "complete": "Прочитано всю доступну історію", "period": "Прочитано весь вибраний період",
    "limit": "Досягнуто ліміту повідомлень на чат",
    "partial": "Telegram віддав історію не з початку: ранніші повідомлення приховані від нових учасників "
               "або видалені",
}


def iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def naive_utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def csv_cell(value):
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def normalize_source(line):
    """(нормалізоване ім'я, None) | (None, код помилки) | (None, None) для порожнього рядка."""
    text = (line or "").strip().strip("<>").strip()
    if not text:
        return None, None
    if match := LINK.fullmatch(text):
        path = match.group(1).split("?", 1)[0].split("#", 1)[0].strip("/")
        if path.startswith(("+", "joinchat")):
            return None, "invite"
        parts = [part for part in path.split("/") if part]
        if parts[:1] == ["s"]:
            parts = parts[1:]
        if not parts:
            return None, "unsupported"
        text = parts[0]
    elif "/" in text or "://" in text or text.lower().startswith(("www.", "http")):
        return None, "unsupported"
    text = text.removeprefix("@")
    if not USERNAME.fullmatch(text) or text.endswith("_"):
        return None, "invalid"
    return text.lower(), None


def parse_sources(lines):
    seen, items = set(), []
    for line in lines:
        source, error = normalize_source(line)
        if source is None and error is None:
            continue
        duplicate = source is not None and source in seen
        if source:
            seen.add(source)
        items.append({"line": line.strip()[:200], "source": source, "error": error, "duplicate": duplicate})
    return {"items": items, "total": len(items), "unique": len(seen),
            "duplicates": sum(item["duplicate"] for item in items),
            "invalid": sum(item["error"] is not None for item in items)}


async def permission_levels(db, chat_ids):
    """chat_id -> "contacts" | "stats" | None за поточними рішеннями оператора."""
    rows = (await db.execute(select(TelegramSourcePermission.telegram_chat_id, TelegramSourcePermission.operation)
                             .where(TelegramSourcePermission.telegram_chat_id.in_(chat_ids),
                                    TelegramSourcePermission.operation.in_(("author_stats", "author_contacts")),
                                    TelegramSourcePermission.allowed.is_(True)))).all()
    levels = dict.fromkeys(chat_ids)
    for chat_id, operation in rows:
        if operation == "author_contacts":
            levels[chat_id] = "contacts"
        elif levels[chat_id] is None:
            levels[chat_id] = "stats"
    return levels


class SourcesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: int = Field(gt=0)
    sources: list[Annotated[str, Field(max_length=300)]] = Field(min_length=1, max_length=MAX_SOURCES * 2)
    request_key: str | None = Field(None, min_length=8, max_length=64)


class PermissionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    level: Literal["none", "stats", "contacts"]


class Filters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exclude_bots: StrictBool = True
    exclude_admins: StrictBool = False
    # Анонімні адміністратори, публікації від імені каналів і службові події не мають особи-автора:
    # вони завжди виключаються з авторів і показуються окремими лічильниками.
    exclude_anonymous: Literal[True] = True
    exclude_channels: Literal[True] = True
    only_authors: Literal[True] = True
    dedupe: StrictBool = True
    only_username: StrictBool = False
    min_messages: int = Field(1, ge=1, le=100000)


class JobInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field("Парсинг авторів", min_length=1, max_length=120)
    account_id: int = Field(gt=0)
    sources: list[Annotated[str, Field(max_length=300)]] = Field(min_length=1, max_length=MAX_SOURCES * 2)
    period: Literal["all", "24h", "3d", "7d", "14d", "30d", "90d", "custom"] = "all"
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    timezone: str = Field("Europe/Kyiv", max_length=64)
    max_messages: int | None = Field(None, ge=1, le=10_000_000)  # None — без обмеження
    filters: Filters = Field(default_factory=Filters)
    request_key: str | None = Field(None, min_length=8, max_length=64)

    @field_validator("timezone")
    @classmethod
    def zone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Невідомий часовий пояс") from None
        return value


def check_handler(adapter):
    """Перевірка одного джерела: знайти публічну групу й визначити, чи акаунт уже її учасник."""
    async def handle(sessions, job_id, item_id, phase):
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            account = await db.get(TelegramAccount, item.account_id)
            source, phone = item.key, account.phone
        result = await adapter.resolve_author_source(phone, source)
        now = utc_now()
        async with sessions() as db:
            if result.chat_id is not None and result.chat_type in GROUP_TYPES:
                # Каталог чатів потрібен для рішень про обробку; наявний запис синхронізації не змінюється.
                await db.execute(insert(TelegramChat).values(
                    telegram_chat_id=result.chat_id, title=result.title or source, username=result.username,
                    chat_type=result.chat_type, observed_at=now).on_conflict_do_nothing())
            values = {"status": result.status, "chat_id": result.chat_id, "title": result.title,
                      "chat_type": result.chat_type, "checked_at": now}
            await db.execute(insert(MessageAuthorSource).values(account_id=item.account_id, source=source, **values)
                             .on_conflict_do_update(index_elements=["account_id", "source"], set_=values))
            item = await db.get(AccountOperationItem, item_id)
            await set_item(db, item, "done", None, source_status=result.status, chat_id=result.chat_id, title=result.title,
                           chat_type=result.chat_type)
            await db.commit()
    return handle


def author_handler(adapter):
    async def handle(sessions, job_id, item_id, phase):
        async with sessions() as db:
            job = await db.get(AccountOperationJob, job_id)
            item = await db.get(AccountOperationItem, item_id)
            account = await db.get(TelegramAccount, item.account_id)
            payload, data, chat_id = dict(job.payload), dict(item.data), int(item.key)
            level = (await permission_levels(db, [chat_id]))[chat_id]
            if level is None:
                await set_item(db, item, "failed", "permission_revoked")
                await record_event(db, job_id, "item_failed", item_id, reason="permission_revoked")
                await db.commit()
                return
        since = datetime.fromisoformat(payload["since"]) if payload.get("since") else None
        until = datetime.fromisoformat(payload["until"])
        maximum = payload.get("max_messages")
        if "admins_checked" not in data:
            admins = await adapter.read_chat_admin_ids(account.phone, chat_id)
            data.update(admins_checked=True, admin_ids=sorted(admins) if admins is not None else None)
            await asyncio.sleep(PAGE_PACE)
        admin_ids = set(data["admin_ids"]) if data.get("admin_ids") is not None else None
        cursor, read = int(data.get("cursor", 0)), int(data.get("read", 0))
        skipped, duplicates = dict(data.get("skipped", {})), int(data.get("duplicates", 0))
        oldest_id, oldest_at = data.get("oldest_id"), data.get("oldest_at")
        history = None
        while history is None:
            limit = PAGE if maximum is None else min(PAGE, maximum - read)
            if limit <= 0:
                history = "limit"
                break
            try:
                page = await adapter.read_parser_authors_page(account.phone, chat_id, cursor, limit,
                                                              before=until.replace(tzinfo=timezone.utc))
            except adapter.SourceUnavailable as error:
                async with sessions() as db:
                    item = await db.get(AccountOperationItem, item_id)
                    await set_item(db, item, "failed", f"source_{error.reason}")
                    await record_event(db, job_id, "item_failed", item_id, reason=f"source_{error.reason}")
                    await db.commit()
                return
            rows = []
            for message in page:
                sent = message.date.astimezone(timezone.utc).replace(tzinfo=None)
                if oldest_id is None or message.message_id < oldest_id:
                    oldest_id, oldest_at = message.message_id, iso(sent)
                if sent >= until:
                    continue
                if since is not None and sent < since:
                    history = "period"
                    break
                read += 1
                if message.author_kind in SKIP_KINDS:
                    skipped[message.author_kind] = skipped.get(message.author_kind, 0) + 1
                    continue
                username = message.username if level == "contacts" else None
                if not message.username:
                    skipped["no_username"] = skipped.get("no_username", 0) + 1
                rows.append({"job_id": job_id, "chat_id": chat_id, "message_id": message.message_id,
                             "author_id": message.author_id, "author_kind": message.author_kind,
                             "username": username, "sent_at": sent,
                             "is_admin": None if admin_ids is None else message.author_id in admin_ids})
            if page:
                cursor = page[-1].message_id
            if history is None and len(page) < limit:
                # Сторінки скінчилися: історія доступна з початку, лише якщо дійшли до перших повідомлень.
                history = "complete" if (oldest_id or 0) <= 2 else "partial"
            async with sessions() as db:
                if rows:
                    existing = await db.scalar(select(func.count()).select_from(MessageAuthorRecord).where(
                        MessageAuthorRecord.job_id == job_id, MessageAuthorRecord.chat_id == chat_id,
                        MessageAuthorRecord.message_id.in_([row["message_id"] for row in rows])))
                    duplicates += existing or 0  # повторна сторінка не подвоює лічильники
                    await db.execute(insert(MessageAuthorRecord).values(rows).on_conflict_do_nothing())
                item = await db.get(AccountOperationItem, item_id)
                job = await db.get(AccountOperationJob, job_id)
                status = job.status
                done = history is not None
                if done:
                    data.pop("admin_ids", None)
                state = "done" if done else ("pending" if status != "running" else "running")
                await set_item(db, item, state, None, **{
                    **data, "cursor": cursor, "read": read, "skipped": skipped, "duplicates": duplicates,
                    "oldest_id": oldest_id, "oldest_at": oldest_at, "history": history,
                    "admin_status": "known" if admin_ids is not None else "unknown"})
                if done:
                    await record_event(db, job_id, "chat_done", item_id, read=read)
                await db.commit()
            if done or status != "running":
                return
            await asyncio.sleep(PAGE_PACE)
    return handle


def message_authors_router(get_db, runner, adapter=None):
    if adapter is None:
        import telegram_service as adapter
    router = APIRouter(prefix="/api/message-authors")
    DB = Annotated[AsyncSession, Depends(get_db)]
    runner.register("authors", author_handler(adapter))
    runner.register("author_check", check_handler(adapter))
    required_job, view = add_job_routes(router, ("authors",), runner, DB)

    @router.post("/sources/parse")
    async def parse(data: SourcesInput):
        """Нормалізація вставленого списку без звернень до Telegram."""
        return parse_sources(data.sources)

    @router.post("/checks", status_code=201)
    async def create_check(data: SourcesInput, db: DB):
        """Перевірка доступності: окреме фонове завдання акаунта, по одному запиту на джерело."""
        account = await db.get(TelegramAccount, data.account_id)
        if account is None:
            raise HTTPException(404, "Акаунт не знайдено")
        parsed = parse_sources(data.sources)
        sources = list(dict.fromkeys(item["source"] for item in parsed["items"] if item["source"]))
        if not sources:
            raise HTTPException(422, "Немає коректних джерел для перевірки")
        if len(sources) > MAX_SOURCES:
            raise HTTPException(422, f"За раз можна перевірити до {MAX_SOURCES} джерел")
        job, created = await create_job(
            db, "author_check", title=f"Перевірка {len(sources)} джерел", status="running",
            payload={"account_id": data.account_id, "parsed": {key: parsed[key] for key in
                                                               ("total", "unique", "duplicates", "invalid")},
                     "invalid": [item for item in parsed["items"] if item["error"]]},
            request_key=data.request_key, items=[(source, data.account_id, {}) for source in sources])
        if created:
            runner.spawn(job.id, "author_check")
        return await check_view(db, job)

    async def check_view(db, job):
        items = list(await db.scalars(select(AccountOperationItem).where(AccountOperationItem.job_id == job.id)
                                      .order_by(AccountOperationItem.position)))
        chat_ids = [item.data["chat_id"] for item in items if item.data.get("chat_id")]
        levels = await permission_levels(db, chat_ids) if chat_ids else {}
        rows = []
        for item in items:
            status = item.data.get("source_status") or ("error" if item.status == "failed" else None)
            if item.reason == "flood_wait":
                status = "rate_limited"
            rows.append({"source": item.key, "state": item.status, "status": status,
                         "label": SOURCE_LABELS.get(status) if status else None, "reason": item.reason,
                         "chat_id": item.data.get("chat_id"), "title": item.data.get("title"),
                         "permission": levels.get(item.data.get("chat_id")) or "none"})
        counts = {"available": sum(row["status"] == "available" for row in rows),
                  "unavailable": sum(row["status"] not in (None, "available") for row in rows),
                  "pending": sum(row["status"] is None for row in rows),
                  "invalid": len(job.payload.get("invalid", []))}
        return {**job_view(job), "active": runner.running(job.id), "rows": rows, "counts": counts,
                "invalid": [{**item, "label": SOURCE_LABELS.get(item["error"], item["error"])}
                            for item in job.payload.get("invalid", [])], "parsed": job.payload.get("parsed")}

    @router.get("/checks/{job_id}")
    async def get_check(job_id: int, db: DB):
        job = await db.get(AccountOperationJob, job_id)
        if job is None or job.module != "author_check":
            raise HTTPException(404, "Перевірку не знайдено")
        return await check_view(db, job)

    @router.put("/sources/{chat_id}/permission")
    async def set_permission(chat_id: int, data: PermissionInput, db: DB):
        chat = await db.get(TelegramChat, chat_id)
        if chat is None or chat.chat_type not in GROUP_TYPES:
            raise HTTPException(404, "Групу не знайдено")
        await write_source_permission(db, chat_id, "author_stats", data.level in ("stats", "contacts"))
        await write_source_permission(db, chat_id, "author_contacts", data.level == "contacts")
        await db.commit()
        return {"chat_id": chat_id, "permission": data.level}

    @router.post("/jobs", status_code=201)
    async def start(data: JobInput, db: DB):
        now = utc_now()
        if data.period == "custom":
            if data.since is None or data.until is None:
                raise HTTPException(422, "Для власного періоду вкажіть початок і кінець")
            since, until = naive_utc(data.since), min(naive_utc(data.until), now)
            if since >= until:
                raise HTTPException(422, "Початок періоду має бути раніше за кінець і не в майбутньому")
        else:
            until = now
            since = None if data.period == "all" else now - PERIODS[data.period]
        account = await db.get(TelegramAccount, data.account_id)
        if account is None:
            raise HTTPException(404, "Акаунт не знайдено")
        parsed = parse_sources(data.sources)
        sources = list(dict.fromkeys(item["source"] for item in parsed["items"] if item["source"]))
        if not sources:
            raise HTTPException(422, "Немає коректних джерел")
        if len(sources) > MAX_SOURCES:
            raise HTTPException(422, f"За одне завдання — до {MAX_SOURCES} джерел")
        checks = {row.source: row for row in await db.scalars(select(MessageAuthorSource).where(
            MessageAuthorSource.account_id == data.account_id, MessageAuthorSource.source.in_(sources)))}
        unchecked = [source for source in sources
                     if source not in checks or now - checks[source].checked_at > CHECK_FRESH]
        if unchecked:
            raise HTTPException(409, "Спершу перевірте доступність чатів цим акаунтом: @" + ", @".join(unchecked[:10]))
        chats, excluded = {}, []
        for source in sources:
            row = checks[source]
            if row.status == "available" and row.chat_id is not None:
                chats.setdefault(row.chat_id, (source, row.title or source))
            else:
                excluded.append({"source": source, "status": row.status, "label": SOURCE_LABELS.get(row.status)})
        if not chats:
            raise HTTPException(422, "Немає доступних чатів: акаунт має бути учасником групи")
        levels = await permission_levels(db, list(chats))
        if denied := [title for chat_id, (_, title) in chats.items() if levels[chat_id] is None]:
            raise HTTPException(403, "Обробку авторів не погоджено для чатів: " + ", ".join(denied))
        payload = {"name": data.name.strip(), "account_id": data.account_id, "sources": sources,
                   "chat_ids": list(chats), "period": data.period, "since": since.isoformat() if since else None,
                   "until": until.isoformat(), "timezone": data.timezone, "max_messages": data.max_messages,
                   "filters": data.filters.model_dump(), "excluded": excluded, "parsed": {
                       key: parsed[key] for key in ("total", "unique", "duplicates", "invalid")}}
        job, created = await create_job(
            db, "authors", title=data.name.strip(), payload=payload, status="running", request_key=data.request_key,
            items=[(chat_id, data.account_id, {"title": title, "source": source})
                   for chat_id, (source, title) in chats.items()])
        if created:
            runner.spawn(job.id, "authors")
        return await view(db, job)

    @router.post("/jobs/{job_id}/retry-failed")
    async def retry_failed(job_id: int, db: DB):
        """Повтор невдалих чатів у тому самому завданні: прочитане не повторюється, дублікати відкидаються."""
        job = await required_job(db, job_id)
        if runner.running(job.id) or job.status in ("running", "stopping"):
            raise HTTPException(409, "Завдання ще виконується")
        failed = list(await db.scalars(select(AccountOperationItem).where(
            AccountOperationItem.job_id == job.id, AccountOperationItem.status == "failed")))
        if not failed:
            raise HTTPException(409, "Невдалих чатів немає")
        for item in failed:
            await set_item(db, item, "pending", None)
        job.status, job.reason, job.finished_at, job.updated_at = "running", None, None, utc_now()
        await record_event(db, job.id, "retry_failed", items=len(failed))
        await db.commit()
        runner.spawn(job.id, "authors")
        return await view(db, job)

    def effective_filters(job, overrides):
        filters = {**Filters().model_dump(), **(job.payload.get("filters") or {})}
        filters.update({key: value for key, value in overrides.items() if value is not None})
        return filters

    async def author_rows(db, job, filters, q=""):
        chat_ids = job.payload["chat_ids"]
        levels = await permission_levels(db, chat_ids)
        contacts = [chat_id for chat_id, level in levels.items() if level == "contacts"]
        record = MessageAuthorRecord
        group = [record.author_id] if filters["dedupe"] else [record.author_id, record.chat_id]
        grouped = select(
            record.author_id, (record.chat_id if not filters["dedupe"] else literal(None)).label("chat_id"),
            func.count().label("messages"), func.count(func.distinct(record.chat_id)).label("chats"),
            func.min(record.sent_at).label("first_at"), func.max(record.sent_at).label("last_at"),
            func.max(case((record.author_kind == "bot", 1), else_=0)).label("bot"),
            func.max(case((record.is_admin.is_(True), 2), (record.is_admin.is_(None), 1), else_=0)).label("admin"),
            func.max(case((record.chat_id.in_(contacts), 1), else_=0)).label("in_contacts"),
        ).where(record.job_id == job.id).group_by(*group).having(func.count() >= filters["min_messages"]).subquery()
        # Найновіше публічне ім'я: зміна username не створює нову особу.
        newest = select(record.username).where(
            record.job_id == job.id, record.author_id == grouped.c.author_id, record.username.is_not(None),
            record.chat_id.in_(contacts)).order_by(record.sent_at.desc()).limit(1).scalar_subquery()
        query = select(grouped, newest.label("username"))
        if filters["exclude_bots"]:
            query = query.where(grouped.c.bot == 0)
        if filters["exclude_admins"]:
            query = query.where(grouped.c.admin != 2)
        rows = query.subquery()
        query = select(rows)
        if filters["only_username"]:
            query = query.where(rows.c.username.is_not(None))
        if q.strip():
            query = query.where(func.lower(rows.c.username).contains(q.strip().lstrip("@").lower()))
        return query, rows, levels

    @router.get("/jobs/{job_id}/summary")
    async def summary(job_id: int, db: DB):
        job = await required_job(db, job_id)
        filters = effective_filters(job, {})
        # Лічильники — для набору за фільтрами завдання (виключені боти й адміністратори не рахуються авторами).
        query, rows, levels = await author_rows(db, job, {**filters, "only_username": False, "dedupe": True})
        everyone, all_rows, _ = await author_rows(db, job, {**filters, "exclude_bots": False, "exclude_admins": False,
                                                            "only_username": False, "dedupe": True, "min_messages": 1})
        all_rows = everyone.subquery()
        bots_total, admins_total = (await db.execute(select(
            func.coalesce(func.sum(all_rows.c.bot), 0),
            func.coalesce(func.sum(case((all_rows.c.admin == 2, 1), else_=0)), 0)))).one()
        rows = query.subquery()
        totals = (await db.execute(select(
            func.count(), func.coalesce(func.sum(rows.c.chats), 0), func.coalesce(func.sum(rows.c.bot), 0),
            func.coalesce(func.sum(case((rows.c.admin == 2, 1), else_=0)), 0),
            func.coalesce(func.sum(case((rows.c.admin == 1, 1), else_=0)), 0),
            func.coalesce(func.sum(case((rows.c.username.is_not(None), 1), else_=0)), 0),
            func.coalesce(func.sum(rows.c.messages), 0),
        ))).one()
        unique, appearances, _, _, admin_unknown, with_username, messages = totals
        bots, admins = bots_total, admins_total
        export_query, export_rows, _ = await author_rows(db, job, filters)
        exportable = await db.scalar(select(func.count()).select_from(
            export_query.where(export_rows.c.in_contacts == 1, export_rows.c.username.is_not(None)).subquery()))
        items = list(await db.scalars(select(AccountOperationItem).where(AccountOperationItem.job_id == job.id)
                                      .order_by(AccountOperationItem.position)))
        skipped, read, duplicate_messages = {}, 0, 0
        for item in items:
            read += item.data.get("read", 0)
            duplicate_messages += item.data.get("duplicates", 0)
            for key, value in (item.data.get("skipped") or {}).items():
                skipped[key] = skipped.get(key, 0) + value
        end = job.finished_at or (utc_now() if job.status in ("running", "stopping") else job.updated_at)
        current = next((item.data.get("title") for item in items if item.status == "running"), None)
        mode = "contacts" if any(level == "contacts" for level in levels.values()) else "stats"
        return {
            "mode": mode, "authors": unique, "messages": messages, "bots": bots, "admins": admins,
            "admin_unknown": admin_unknown, "with_username": with_username, "without_username": unique - with_username,
            "duplicates_removed": appearances - unique, "duplicate_messages": duplicate_messages,
            "bots_excluded": bots if filters["exclude_bots"] else 0,
            "admins_excluded": admins if filters["exclude_admins"] else 0, "exportable": exportable if mode == "contacts" else 0,
            "messages_read": read, "skipped": skipped, "chats_total": len(items),
            "chats_done": sum(item.status == "done" for item in items),
            "chats_failed": sum(item.status == "failed" for item in items),
            "runtime_seconds": max(0, int((end - job.started_at).total_seconds())) if job.started_at and end else 0,
            "current_chat": current, "filters": filters, "excluded": job.payload.get("excluded", []),
            "chats": [{"chat_id": int(item.key), "title": item.data.get("title"), "source": item.data.get("source"),
                       "status": item.status, "reason": item.reason, "read": item.data.get("read", 0),
                       "permission": levels.get(int(item.key)) or "none", "history": item.data.get("history"),
                       "history_label": HISTORY_LABELS.get(item.data.get("history")),
                       "oldest_at": item.data.get("oldest_at"), "admin_status": item.data.get("admin_status")}
                      for item in items],
        }

    sorts = {"messages": "messages", "chats": "chats", "first": "first_at", "last": "last_at", "username": "username"}

    @router.get("/jobs/{job_id}/authors")
    async def authors(job_id: int, db: DB, q: Annotated[str, Query(max_length=64)] = "",
                      sort: Literal["messages", "chats", "first", "last", "username"] = "messages",
                      descending: bool = True, offset: Annotated[int, Query(ge=0)] = 0,
                      limit: Annotated[int, Query(ge=1, le=200)] = 50,
                      exclude_bots: bool | None = None, exclude_admins: bool | None = None,
                      only_username: bool | None = None, dedupe: bool | None = None,
                      min_messages: Annotated[int | None, Query(ge=1, le=100000)] = None):
        job = await required_job(db, job_id)
        filters = effective_filters(job, {"exclude_bots": exclude_bots, "exclude_admins": exclude_admins,
                                          "only_username": only_username, "dedupe": dedupe,
                                          "min_messages": min_messages})
        query, rows, levels = await author_rows(db, job, filters, q)
        if not any(level == "contacts" for level in levels.values()):
            return {"mode": "stats", "total": 0, "rows": [], "filters": filters}  # лише агрегати
        # Рядки — лише автори з погоджених для контактів чатів; решта входить тільки в загальні лічильники.
        query = query.where(rows.c.in_contacts == 1)
        total = await db.scalar(select(func.count()).select_from(query.subquery()))
        column = rows.c[sorts[sort]]
        order = column.desc() if descending else column.asc()
        result = (await db.execute(query.order_by(order.nulls_last(), rows.c.author_id, rows.c.chat_id)
                                   .offset(offset).limit(limit))).all()
        ids = [row.author_id for row in result]
        titles = {chat.telegram_chat_id: chat.title for chat in await db.scalars(
            select(TelegramChat).where(TelegramChat.telegram_chat_id.in_(job.payload["chat_ids"])))}
        details = {}
        if ids:
            record = MessageAuthorRecord
            for author_id, chat_id, count, first, last in (await db.execute(select(
                    record.author_id, record.chat_id, func.count(), func.min(record.sent_at), func.max(record.sent_at),
            ).where(record.job_id == job.id, record.author_id.in_(ids)).group_by(record.author_id, record.chat_id))).all():
                details.setdefault(author_id, []).append({
                    "chat_id": chat_id, "title": titles.get(chat_id), "messages": count,
                    "first_at": iso(first), "last_at": iso(last)})
        return {"mode": "contacts", "total": total, "filters": filters, "rows": [{
            "key": hashlib.sha256(f"{job.id}:{row.author_id}:{row.chat_id}".encode()).hexdigest()[:12],
            "username": row.username, "messages": row.messages, "chats": row.chats,
            "chat": titles.get(row.chat_id) if row.chat_id is not None else None,
            "first_at": iso(row.first_at), "last_at": iso(row.last_at), "bot": bool(row.bot),
            "admin": {2: True, 1: None, 0: False}[row.admin],
            "per_chat": [entry for entry in details.get(row.author_id, [])
                         if row.chat_id is None or entry["chat_id"] == row.chat_id],
        } for row in result]}

    async def export_rows(db, job):
        filters = {**effective_filters(job, {}), "dedupe": True}
        query, rows, levels = await author_rows(db, job, filters)
        if not any(level == "contacts" for level in levels.values()):
            raise HTTPException(403, "Для вибраних чатів дозволено лише статистику: контакти не вивантажуються")
        return (await db.execute(query.where(rows.c.in_contacts == 1, rows.c.username.is_not(None))
                                 .order_by(rows.c.messages.desc(), rows.c.username))).all()

    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

    @router.get("/jobs/{job_id}/authors.txt")
    async def export_txt(job_id: int, db: DB):
        """Лише публічні @username дозволених контактів: по одному в рядку, без нумерації й повторів."""
        job = await required_job(db, job_id)
        names = list(dict.fromkeys(f"@{row.username}" for row in await export_rows(db, job)))
        return Response("\n".join(names), media_type="text/plain; charset=utf-8", headers={
            **headers, "Content-Disposition": f'attachment; filename="message-authors-{job.id}.txt"'})

    @router.get("/jobs/{job_id}/authors.csv")
    async def export_csv(job_id: int, db: DB):
        """CSV для Excel у Windows: UTF-8 з BOM, роздільник «;», значення екрануються від формул."""
        job = await required_job(db, job_id)
        zone = ZoneInfo(job.payload.get("timezone") or "UTC")
        local = lambda value: value.replace(tzinfo=timezone.utc).astimezone(zone).strftime("%Y-%m-%d %H:%M")
        buffer = io.StringIO()
        writer = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
        writer.writerow(["№", "Username", "Повідомлень", "Кількість чатів", "Перша активність", "Остання активність"])
        for number, row in enumerate(await export_rows(db, job), 1):
            writer.writerow([number, csv_cell(row.username), row.messages, row.chats, local(row.first_at),
                             local(row.last_at)])
        return Response("\ufeff" + buffer.getvalue(), media_type="text/csv; charset=utf-8", headers={
            **headers, "Content-Disposition": f'attachment; filename="message-authors-{job.id}.csv"'})

    @router.get("/active-count")
    async def active_count(db: DB):
        return {"active": await db.scalar(select(func.count()).select_from(AccountOperationJob).where(
            AccountOperationJob.module == "authors",
            AccountOperationJob.status.in_(("running", "paused", "stopping", "interrupted"))))}

    return router

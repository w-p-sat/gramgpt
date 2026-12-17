"""Парсер → Автори повідомлень.

Враховуються лише ті, хто писав у вибраних погоджених чатах за вибраний період. Список учасників не
вивантажується, тексти повідомлень і телефони не зберігаються, у групи ніхто не вступає.

- Доступ (акаунт є активним учасником із правом читання) і дозвіл на обробку перевіряються окремо.
  Дозвіл: ``author_stats`` — лише агреговані лічильники; ``author_contacts`` — ще й публічні @username.
- Дедуплікація: повідомлення — за (chat_id, message_id), люди — за Telegram user_id.
- Результати не передаються автоматично в розсилки чи праймінг. Участь у чаті не є згодою на звернення.
"""
import asyncio
import csv
import hashlib
import io
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from account_operations import (
    AccountOperationItem, AccountOperationJob, add_job_routes, create_job, record_event, set_item, utc_now,
)
from account_operations_models import MessageAuthorRecord
from chat_sync_service import write_source_permission
from models import TelegramAccount, TelegramAccountChat, TelegramChat, TelegramSourcePermission

PAGE, PAGE_PACE, MAX_PERIOD = 50, 1.5, timedelta(days=366)
GROUP_TYPES = ("group", "supergroup")
SKIP_KINDS = ("service", "anonymous", "channel", "deleted")


def iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def naive_utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def csv_cell(value):
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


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


def access_condition(account_id):
    return and_(TelegramAccountChat.account_id == account_id, TelegramAccountChat.active.is_(True),
                TelegramAccountChat.rights["can_read"].as_boolean().is_(True))


class PermissionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    level: Literal["none", "stats", "contacts"]


class JobInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: int = Field(gt=0)
    chat_ids: list[int] = Field(min_length=1, max_length=50)
    since: AwareDatetime
    until: AwareDatetime
    timezone: str = Field("Europe/Kyiv", max_length=64)
    max_messages: int = Field(1000, ge=1, le=20000)
    min_messages: int = Field(1, ge=1, le=1000)
    request_key: str | None = Field(None, min_length=8, max_length=64)

    @field_validator("timezone")
    @classmethod
    def zone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Невідомий часовий пояс") from None
        return value

    @field_validator("chat_ids")
    @classmethod
    def unique(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Чати повторюються")
        return value


def author_handler(adapter):
    async def handle(sessions, job_id, item_id, phase):
        async with sessions() as db:
            job = await db.get(AccountOperationJob, job_id)
            item = await db.get(AccountOperationItem, item_id)
            account = await db.get(TelegramAccount, item.account_id)
            payload, data, chat_id = dict(job.payload), dict(item.data), int(item.key)
            access = await db.scalar(select(TelegramAccountChat.account_id).where(
                access_condition(item.account_id), TelegramAccountChat.telegram_chat_id == chat_id))
            level = (await permission_levels(db, [chat_id]))[chat_id]
            if not access or level is None:
                reason = "chat_inaccessible" if not access else "permission_revoked"
                await set_item(db, item, "failed", reason)
                await record_event(db, job_id, "item_failed", item_id, reason=reason)
                await db.commit()
                return
        since, until = datetime.fromisoformat(payload["since"]), datetime.fromisoformat(payload["until"])
        if "admins_checked" not in data:
            admins = await adapter.read_chat_admin_ids(account.phone, chat_id)
            data.update(admins_checked=True, admin_ids=sorted(admins) if admins is not None else None)
            await asyncio.sleep(PAGE_PACE)
        admin_ids = set(data["admin_ids"]) if data.get("admin_ids") is not None else None
        cursor, read = int(data.get("cursor", 0)), int(data.get("read", 0))
        skipped = dict(data.get("skipped", {}))
        finished = False
        while not finished:
            limit = min(PAGE, payload["max_messages"] - read)
            if limit <= 0:
                skipped["limit_reached"] = 1
                break
            page = await adapter.read_parser_authors_page(account.phone, chat_id, cursor, limit,
                                                          before=until.replace(tzinfo=timezone.utc))
            rows = []
            for message in page:
                sent = message.date.astimezone(timezone.utc).replace(tzinfo=None)
                if sent >= until:
                    continue
                if sent < since:
                    finished = True
                    break
                read += 1
                if message.author_kind in SKIP_KINDS:
                    skipped[message.author_kind] = skipped.get(message.author_kind, 0) + 1
                    continue
                if not message.username:
                    skipped["no_username"] = skipped.get("no_username", 0) + 1
                rows.append({"job_id": job_id, "chat_id": chat_id, "message_id": message.message_id,
                             "author_id": message.author_id, "author_kind": message.author_kind,
                             "username": message.username, "sent_at": sent,
                             "is_admin": None if admin_ids is None else message.author_id in admin_ids})
            if page:
                cursor = page[-1].message_id
            if len(page) < limit:
                finished = True
            async with sessions() as db:
                if rows:
                    await db.execute(insert(MessageAuthorRecord).values(rows).on_conflict_do_nothing())
                item = await db.get(AccountOperationItem, item_id)
                job = await db.get(AccountOperationJob, job_id)
                status = job.status
                done = finished or read >= payload["max_messages"]
                if done:
                    data.pop("admin_ids", None)
                state = "done" if done else ("pending" if status != "running" else "running")
                await set_item(db, item, state, None, **{**data, "cursor": cursor, "read": read, "skipped": skipped,
                                                        "admin_status": "known" if admin_ids is not None
                                                        else "unknown"})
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
    required_job, view = add_job_routes(router, ("authors",), runner, DB)

    @router.get("/sources")
    async def sources(db: DB, account_id: int | None = None):
        """Погоджені групи каталогу з доступом акаунта й окремо — рішення про обробку авторів."""
        query = select(TelegramChat).where(TelegramChat.chat_type.in_(GROUP_TYPES)).order_by(TelegramChat.title)
        chats = list(await db.scalars(query))
        ids = [chat.telegram_chat_id for chat in chats]
        levels = await permission_levels(db, ids) if ids else {}
        access = set()
        if account_id is not None and ids:
            access = set(await db.scalars(select(TelegramAccountChat.telegram_chat_id).where(
                access_condition(account_id), TelegramAccountChat.telegram_chat_id.in_(ids))))
        readers = {}
        for chat_id, reader in (await db.execute(select(
                TelegramAccountChat.telegram_chat_id, TelegramAccountChat.account_id).where(
                TelegramAccountChat.active.is_(True), TelegramAccountChat.rights["can_read"].as_boolean().is_(True),
                TelegramAccountChat.telegram_chat_id.in_(ids)))).all() if ids else []:
            readers.setdefault(chat_id, []).append(reader)
        return [{"chat_id": chat.telegram_chat_id, "title": chat.title, "username": chat.username,
                 "chat_type": chat.chat_type, "permission": levels.get(chat.telegram_chat_id) or "none",
                 "access": chat.telegram_chat_id in access if account_id is not None else None,
                 "readers": sorted(readers.get(chat.telegram_chat_id, []))} for chat in chats]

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
        since, until = naive_utc(data.since), naive_utc(data.until)
        if since >= until:
            raise HTTPException(422, "Початок періоду має бути раніше за кінець")
        if until - since > MAX_PERIOD:
            raise HTTPException(422, "Період не може перевищувати 366 днів")
        if since > utc_now():
            raise HTTPException(422, "Період ще не почався")
        account = await db.get(TelegramAccount, data.account_id)
        if account is None:
            raise HTTPException(404, "Акаунт не знайдено")
        chats = {chat.telegram_chat_id: chat for chat in await db.scalars(
            select(TelegramChat).where(TelegramChat.telegram_chat_id.in_(data.chat_ids)))}
        not_groups = [chat_id for chat_id in data.chat_ids
                      if chat_id not in chats or chats[chat_id].chat_type not in GROUP_TYPES]
        if not_groups:
            raise HTTPException(422, "Вибрано не групу або чат поза каталогом")
        access = set(await db.scalars(select(TelegramAccountChat.telegram_chat_id).where(
            access_condition(data.account_id), TelegramAccountChat.telegram_chat_id.in_(data.chat_ids))))
        if missing := [chats[chat_id].title for chat_id in data.chat_ids if chat_id not in access]:
            raise HTTPException(403, "Акаунт не має доступу до чатів (у групи не вступаємо автоматично): "
                                + ", ".join(missing))
        levels = await permission_levels(db, data.chat_ids)
        if denied := [chats[chat_id].title for chat_id in data.chat_ids if levels[chat_id] is None]:
            raise HTTPException(403, "Обробку авторів не погоджено для чатів: " + ", ".join(denied))
        payload = {"account_id": data.account_id, "chat_ids": data.chat_ids, "since": since.isoformat(),
                   "until": until.isoformat(), "timezone": data.timezone, "max_messages": data.max_messages,
                   "min_messages": data.min_messages}
        job, created = await create_job(
            db, "authors", title=f"Автори повідомлень: {len(data.chat_ids)} чатів", payload=payload,
            status="running", request_key=data.request_key,
            items=[(chat_id, data.account_id, {"title": chats[chat_id].title}) for chat_id in data.chat_ids])
        if created:
            runner.spawn(job.id, "authors")
        return await view(db, job)

    async def author_rows(db, job, *, q="", bots="include", admins="include", min_messages=None):
        chat_ids = job.payload["chat_ids"]
        levels = await permission_levels(db, chat_ids)
        contacts = [chat_id for chat_id, level in levels.items() if level == "contacts"]
        minimum = min_messages or job.payload.get("min_messages", 1)
        record = MessageAuthorRecord
        visible_username = func.max(case((record.chat_id.in_(contacts), record.username), else_=None))
        grouped = select(
            record.author_id, func.count().label("messages"), func.count(func.distinct(record.chat_id)).label("chats"),
            func.min(record.sent_at).label("first_at"), func.max(record.sent_at).label("last_at"),
            func.max(case((record.author_kind == "bot", 1), else_=0)).label("bot"),
            func.max(case((record.is_admin.is_(True), 2), (record.is_admin.is_(None), 1), else_=0)).label("admin"),
            visible_username.label("username"),
            func.max(case((record.chat_id.in_(contacts), 1), else_=0)).label("in_contacts"),
        ).where(record.job_id == job.id).group_by(record.author_id).having(func.count() >= minimum).subquery()
        query = select(grouped)
        if bots == "exclude":
            query = query.where(grouped.c.bot == 0)
        elif bots == "only":
            query = query.where(grouped.c.bot == 1)
        if admins == "exclude":
            query = query.where(grouped.c.admin == 0)
        elif admins == "only":
            query = query.where(grouped.c.admin == 2)
        elif admins == "unknown":
            query = query.where(grouped.c.admin == 1)
        if q.strip():
            query = query.where(func.lower(grouped.c.username).contains(q.strip().lstrip("@").lower()))
        return query, grouped, levels

    @router.get("/jobs/{job_id}/summary")
    async def summary(job_id: int, db: DB):
        job = await required_job(db, job_id)
        query, _, levels = await author_rows(db, job)
        rows = query.subquery()
        totals = (await db.execute(select(
            func.count(), func.coalesce(func.sum(rows.c.messages), 0), func.coalesce(func.sum(rows.c.bot), 0),
            func.coalesce(func.sum(case((rows.c.admin == 2, 1), else_=0)), 0),
            func.coalesce(func.sum(case((rows.c.admin == 1, 1), else_=0)), 0),
            func.coalesce(func.sum(case((rows.c.username.is_not(None), 1), else_=0)), 0),
        ))).one()
        items = list(await db.scalars(select(AccountOperationItem).where(AccountOperationItem.job_id == job.id)
                                      .order_by(AccountOperationItem.position)))
        skipped = {}
        for item in items:
            for key, value in (item.data.get("skipped") or {}).items():
                skipped[key] = skipped.get(key, 0) + value
        mode = "contacts" if any(level == "contacts" for level in levels.values()) else "stats"
        return {"mode": mode, "authors": totals[0], "messages": totals[1], "bots": totals[2], "admins": totals[3],
                "admin_unknown": totals[4], "with_username": totals[5], "skipped": skipped,
                "chats": [{"chat_id": int(item.key), "title": item.data.get("title"), "status": item.status,
                           "reason": item.reason, "read": item.data.get("read", 0),
                           "permission": levels.get(int(item.key)) or "none",
                           "admin_status": item.data.get("admin_status")} for item in items]}

    sorts = {"messages": "messages", "chats": "chats", "first": "first_at", "last": "last_at", "username": "username"}

    @router.get("/jobs/{job_id}/authors")
    async def authors(job_id: int, db: DB, q: Annotated[str, Query(max_length=64)] = "",
                      sort: Literal["messages", "chats", "first", "last", "username"] = "messages",
                      descending: bool = True, offset: Annotated[int, Query(ge=0)] = 0,
                      limit: Annotated[int, Query(ge=1, le=200)] = 50,
                      bots: Literal["include", "exclude", "only"] = "include",
                      admins: Literal["include", "exclude", "only", "unknown"] = "include",
                      min_messages: Annotated[int | None, Query(ge=1, le=1000)] = None):
        job = await required_job(db, job_id)
        query, grouped, levels = await author_rows(db, job, q=q, bots=bots, admins=admins, min_messages=min_messages)
        if not any(level == "contacts" for level in levels.values()):
            return {"mode": "stats", "total": 0, "rows": []}  # дозволено лише статистику: лише агрегати
        # Рядки — лише автори з погоджених для контактів чатів; решта входить тільки в загальні лічильники.
        query = query.where(grouped.c.in_contacts == 1)
        total = await db.scalar(select(func.count()).select_from(query.subquery()))
        column = grouped.c[sorts[sort]]
        order = column.desc() if descending else column.asc()
        rows = (await db.execute(query.order_by(order.nulls_last(), grouped.c.author_id)
                                 .offset(offset).limit(limit))).all()
        ids = [row.author_id for row in rows]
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
        return {"mode": "contacts", "total": total, "rows": [{
            "key": hashlib.sha256(f"{job.id}:{row.author_id}".encode()).hexdigest()[:12],
            "username": row.username, "messages": row.messages, "chats": row.chats,
            "first_at": iso(row.first_at), "last_at": iso(row.last_at), "bot": bool(row.bot),
            "admin": {2: True, 1: None, 0: False}[row.admin], "per_chat": details.get(row.author_id, []),
        } for row in rows]}

    @router.get("/jobs/{job_id}/authors.csv")
    async def export(job_id: int, db: DB, bots: Literal["include", "exclude", "only"] = "exclude",
                     admins: Literal["include", "exclude", "only", "unknown"] = "include",
                     min_messages: Annotated[int | None, Query(ge=1, le=1000)] = None):
        """CSV дозволених контактів: лише публічні @username з чатів, погоджених для контактів."""
        job = await required_job(db, job_id)
        query, grouped, levels = await author_rows(db, job, bots=bots, admins=admins, min_messages=min_messages)
        if not any(level == "contacts" for level in levels.values()):
            raise HTTPException(403, "Для вибраних чатів дозволено лише статистику: контакти не вивантажуються")
        rows = (await db.execute(query.where(grouped.c.in_contacts == 1, grouped.c.username.is_not(None))
                                 .order_by(grouped.c.messages.desc(), grouped.c.username))).all()
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["username", "messages", "chats", "first_at", "last_at"])
        for row in rows:
            writer.writerow([csv_cell(row.username), row.messages, row.chats, csv_cell(iso(row.first_at)),
                             csv_cell(iso(row.last_at))])
        return Response("\ufeff" + buffer.getvalue(), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="message-authors-{job.id}.csv"',
            "Cache-Control": "no-store"})

    return router

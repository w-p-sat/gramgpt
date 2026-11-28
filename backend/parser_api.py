import unicodedata
from datetime import timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import delete, func, select, tuple_, update
from sqlalchemy.dialects.sqlite import insert

from automation_control import automation_allowed
from chat_sync_service import SourceImportRequest, get_chat_catalog, import_source_references
from models import CoordinatorTask, CoordinatorTaskActivity, TelegramAccount, TelegramChat, TelegramSourcePermission
from parser_exports import export_response
from parser_models import (
    ParserMessage, ParserProfile, ParserRun, ParserRunMessage, ParserRunSource, ParserStorageSettings,
    ParserStorageUsage, ParserTaskLink,
)
from parser_service import (
    ACTIVE, CHAT_TYPES, MessageKind, ParserOptions, StorageLimits, allowed_source,
    create_run, prune_results, storage_usage, utc_naive, utcnow, write_transaction,
)


def stamp(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value is not None else None


def profile_data(row):
    return {"id": row.id, "name": row.name, **row.options, "next_run_at": stamp(row.next_run_at)}


def run_data(row):
    return {
        "id": row.id, "profile_id": row.profile_id, "options": row.options, "status": row.status,
        "trigger": row.trigger, "created_at": stamp(row.created_at), "finished_at": stamp(row.finished_at),
    }


def result_data(row):
    return {
        "chat_id": row.chat_id, "message_id": row.message_id, "published_at": stamp(row.published_at),
        "edited_at": stamp(row.edited_at), "imported_at": stamp(row.imported_at), "kind": row.kind,
        "content": row.content, "ai_status": "blocked",
    }


class ResultDeletion(BaseModel):
    record_ids: list[Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]] = Field(min_length=1, max_length=500)


async def require_row(db, model, identity):
    if not -(2**63) <= identity < 2**63:
        raise HTTPException(404, "Запис Parsers не знайдено")
    value = await db.get(model, identity)
    if value is None:
        raise HTTPException(404, "Запис Parsers не знайдено")
    return value


async def validate_references(db, options):
    accounts = set(await db.scalars(select(TelegramAccount.id).where(TelegramAccount.id.in_(options.account_ids))))
    sources = set(await db.scalars(select(TelegramChat.telegram_chat_id).where(
        TelegramChat.telegram_chat_id.in_(options.chat_ids), TelegramChat.chat_type.in_(CHAT_TYPES),
    )))
    if accounts != set(options.account_ids) or sources != set(options.chat_ids):
        raise HTTPException(422, "Пул містить невідомий акаунт або непідтримуване джерело")


async def set_profile(db, row, options):
    await validate_references(db, options)
    row.name = options.name
    row.options = options.model_dump(mode="json", exclude={"name"})
    row.next_run_at = utcnow() + timedelta(minutes=options.interval_minutes) if options.interval_minutes else None
    db.add(row)
    await db.commit()
    return profile_data(row)


def validate_result_scope(chat_id, date_from, date_to):
    if date_from and date_to and date_from >= date_to:
        raise HTTPException(422, "Початок інтервалу має передувати кінцю")
    if chat_id is not None and not -(2**63) <= chat_id < 2**63:
        raise HTTPException(422, "Недопустимий ідентифікатор джерела")


def search_results(run_id, chat_id, kind, q, date_from, date_to, sort, *, export=False):
    conditions = [
        ParserRunMessage.run_id == run_id, ParserRunMessage.expires_at > utcnow(),
        allowed_source(ParserMessage.chat_id),
    ]
    if chat_id is not None:
        conditions.append(ParserMessage.chat_id == chat_id)
    if kind is not None:
        conditions.append(ParserMessage.kind == kind)
    if q and q.strip():
        conditions.append(func.instr(ParserMessage.search_text, unicodedata.normalize("NFKC", q).strip().casefold()) > 0)
    if date_from:
        conditions.append(ParserMessage.published_at >= utc_naive(date_from))
    if date_to:
        conditions.append(ParserMessage.published_at < utc_naive(date_to))
    if export:
        membership = select(ParserRunMessage.record_id).where(
            ParserRunMessage.record_id == ParserMessage.id, *conditions[:2],
        ).correlate(ParserMessage).exists()
        stmt = select(ParserMessage).where(membership, *conditions[2:])
    else:
        stmt = select(ParserMessage).join(ParserRunMessage, ParserRunMessage.record_id == ParserMessage.id).where(*conditions)
    if sort == "oldest":
        return stmt.order_by(ParserMessage.published_at, ParserMessage.id)
    return stmt.order_by(ParserMessage.published_at.desc(), ParserMessage.id.desc())


def parser_router(get_db):
    router = APIRouter(prefix="/api/parsers", tags=["Parsers"])

    @router.get("/capabilities")
    async def capabilities():
        return {"ai_status": "blocked", "ai_reason": "telegram_content_not_authorized"}

    @router.get("/sources")
    async def sources(db=Depends(get_db)):
        allowed = set(await db.scalars(select(TelegramSourcePermission.telegram_chat_id).where(
            TelegramSourcePermission.operation == "parser_read", TelegramSourcePermission.allowed.is_(True),
        )))
        return [
            {**item.model_dump(), "permissions": {
                **item.permissions.model_dump(), "parser_read": item.telegram_chat_id in allowed,
            }}
            for item in await get_chat_catalog(db) if item.chat_type in CHAT_TYPES
        ]

    @router.post("/sources/import")
    async def import_sources(data: SourceImportRequest, db=Depends(get_db)):
        return await import_source_references(db, data.entries)

    @router.get("/sources/{chat_id}/neuro")
    async def neuro_source(chat_id: int, db=Depends(get_db)):
        if not -(2**63) <= chat_id < 2**63:
            raise HTTPException(404, "Джерело не знайдено")
        if not await db.scalar(select(allowed_source(chat_id))):
            raise HTTPException(403, "Джерело не дозволено для Parsers")
        source = await require_row(db, TelegramChat, chat_id)
        permissions = set(await db.scalars(select(TelegramSourcePermission.operation).where(
            TelegramSourcePermission.telegram_chat_id == chat_id, TelegramSourcePermission.allowed.is_(True),
        )))
        return {"telegram_chat_id": source.telegram_chat_id, "title": source.title,
                "monitoring": "monitoring" in permissions, "ai_analysis": "ai_analysis" in permissions}

    @router.get("/profiles")
    async def list_profiles(limit: int = Query(50, ge=1, le=100),
                            offset: int = Query(0, ge=0), db=Depends(get_db)):
        return [profile_data(row) for row in await db.scalars(
            select(ParserProfile).order_by(ParserProfile.id.desc()).offset(offset).limit(limit)
        )]

    @router.post("/profiles", status_code=201)
    async def create_profile(data: ParserOptions, db=Depends(get_db)):
        await write_transaction(db)
        return await set_profile(db, ParserProfile(), data)

    @router.get("/profiles/{profile_id}")
    async def get_profile(profile_id: int, db=Depends(get_db)):
        return profile_data(await require_row(db, ParserProfile, profile_id))

    @router.put("/profiles/{profile_id}")
    async def edit_profile(profile_id: int, data: ParserOptions, db=Depends(get_db)):
        await write_transaction(db)
        return await set_profile(db, await require_row(db, ParserProfile, profile_id), data)

    @router.delete("/profiles/{profile_id}")
    async def delete_profile(profile_id: int, db=Depends(get_db)):
        await write_transaction(db)
        row = await require_row(db, ParserProfile, profile_id)
        if await db.scalar(select(ParserRun.id).where(
            ParserRun.profile_id == profile_id, ParserRun.status.in_(ACTIVE),
        ).limit(1)):
            raise HTTPException(409, "Спочатку зупиніть активний запуск")
        await db.delete(row)
        await db.flush()
        await db.execute(delete(ParserStorageUsage))
        await prune_results(db, utcnow())
        await db.commit()
        return {"deleted": True}

    @router.post("/profiles/{profile_id}/start", status_code=201)
    async def start_profile(profile_id: int, db=Depends(get_db)):
        await write_transaction(db)
        profile = await require_row(db, ParserProfile, profile_id)
        if not await db.scalar(select(automation_allowed())):
            raise HTTPException(409, "Автоматизацію вимкнено або призупинено")
        if await db.scalar(select(ParserRun.id).where(
            ParserRun.profile_id == profile_id, ParserRun.status.in_(ACTIVE),
        ).limit(1)):
            raise HTTPException(409, "Профіль уже має активний запуск")
        try:
            run = await create_run(db, profile, "manual", utcnow())
        except ValueError:
            raise HTTPException(422, "Недопустимий інтервал читання") from None
        await db.commit()
        return run_data(run)

    @router.get("/runs")
    async def list_runs(profile_id: int | None = None, limit: int = Query(50, ge=1, le=100),
                        offset: int = Query(0, ge=0), db=Depends(get_db)):
        stmt = select(ParserRun)
        if profile_id is not None:
            stmt = stmt.where(ParserRun.profile_id == profile_id)
        return [run_data(row) for row in await db.scalars(stmt.order_by(ParserRun.id.desc()).offset(offset).limit(limit))]

    @router.get("/runs/{run_id}")
    async def get_run(run_id: int, db=Depends(get_db)):
        run = await require_row(db, ParserRun, run_id)
        rows = await db.execute(select(ParserRunSource, CoordinatorTask.status).outerjoin(
            CoordinatorTask, CoordinatorTask.id == ParserRunSource.task_id,
        ).where(ParserRunSource.run_id == run_id).order_by(ParserRunSource.chat_id))
        counters = ("pages", "scanned", "saved", "filtered", "skipped")
        items = [
            {"chat_id": row.chat_id, "cursor": row.cursor, "status": row.status, "task_status": task_status,
             "last_error": row.last_error, "stop_reason": row.stop_reason,
             "duplicates": row.duplicates,
             **{key: getattr(row, key) for key in counters}}
            for row, task_status in rows
        ]
        totals = {key: sum(item[key] for item in items) for key in counters}
        totals["duplicates"] = (
            None if any(item["duplicates"] is None for item in items) else sum(item["duplicates"] for item in items)
        )
        return {**run_data(run), "sources": items, "totals": totals}

    transitions = {"pause": ("running", "paused"), "resume": ("paused", "running"), "stop": (ACTIVE, "stopped")}

    @router.post("/runs/{run_id}/control/{action}")
    async def control_run(run_id: int, action: Literal["pause", "resume", "stop"], db=Depends(get_db)):
        await write_transaction(db)
        row = await require_row(db, ParserRun, run_id)
        previous, status = transitions[action]
        if row.status != status:
            permitted = previous if isinstance(previous, tuple) else (previous,)
            if row.status not in permitted:
                raise HTTPException(409, "Перехід зі стану запуску недоступний")
            if action == "resume" and not await db.scalar(select(automation_allowed())):
                raise HTTPException(409, "Автоматизацію вимкнено або призупинено")
            row.status = status
            row.control_revision += 1
            if action in ("pause", "stop"):
                category = "parser_paused" if action == "pause" else "parser_stopped"
                await db.execute(update(CoordinatorTask).where(
                    CoordinatorTask.id.in_(select(ParserTaskLink.task_id).where(ParserTaskLink.run_id == run_id)),
                    CoordinatorTask.status == "pending",
                ).values(status="failed", last_error=category, finished_at=utcnow()))
            if action == "stop":
                row.finished_at = utcnow()
        await db.commit()
        return run_data(row)

    @router.get("/runs/{run_id}/errors")
    async def run_errors(run_id: int, limit: int = Query(50, ge=1, le=100), db=Depends(get_db)):
        await require_row(db, ParserRun, run_id)
        rows = await db.execute(select(CoordinatorTaskActivity, ParserTaskLink.chat_id).join(
            ParserTaskLink, ParserTaskLink.task_id == CoordinatorTaskActivity.task_id,
        ).where(ParserTaskLink.run_id == run_id, CoordinatorTaskActivity.error_category.is_not(None))
          .order_by(CoordinatorTaskActivity.occurred_at.desc(), CoordinatorTaskActivity.task_id.desc(),
                    CoordinatorTaskActivity.attempt.desc()).limit(limit))
        errors = [{"chat_id": chat_id, "task_id": event.task_id, "category": event.error_category,
                   "occurred_at": stamp(event.occurred_at), "attempt": event.attempt} for event, chat_id in rows]
        for source in await db.scalars(select(ParserRunSource).where(
            ParserRunSource.run_id == run_id, ParserRunSource.last_error.is_not(None),
        )):
            if not any(item["chat_id"] == source.chat_id and item["category"] == source.last_error for item in errors):
                errors.append({"chat_id": source.chat_id, "task_id": source.task_id, "category": source.last_error,
                               "occurred_at": None, "attempt": None})
        return errors[:limit]

    @router.get("/runs/{run_id}/results")
    async def results(run_id: int, chat_id: int | None = None, kind: MessageKind | None = None,
                      q: str | None = Query(None, max_length=100), date_from: AwareDatetime | None = None,
                      date_to: AwareDatetime | None = None, sort: Literal["newest", "oldest"] = "newest",
                      limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0), db=Depends(get_db)):
        await require_row(db, ParserRun, run_id)
        validate_result_scope(chat_id, date_from, date_to)
        stmt = search_results(run_id, chat_id, kind, q, date_from, date_to, sort)
        total = await db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
        if offset >= total:
            return {"total": total, "items": []}
        ordered = search_results(run_id, chat_id, kind, q, date_from, date_to, sort, export=True)
        rows = await db.scalars(ordered.offset(offset).limit(limit))
        return {"total": total, "items": [{"record_id": row.id, **result_data(row)} for row in rows]}

    @router.get("/runs/{run_id}/export")
    async def export(run_id: int, format: Literal["csv", "xlsx", "json"] = "csv",
                     chat_id: int | None = None, kind: MessageKind | None = None,
                     q: str | None = Query(None, max_length=100), date_from: AwareDatetime | None = None,
                     date_to: AwareDatetime | None = None, sort: Literal["newest", "oldest"] = "newest",
                     db=Depends(get_db)):
        await require_row(db, ParserRun, run_id)
        validate_result_scope(chat_id, date_from, date_to)
        async def items():
            cursor = None
            while True:
                page = search_results(run_id, chat_id, kind, q, date_from, date_to, sort, export=True).limit(250)
                if cursor is not None:
                    key = tuple_(ParserMessage.published_at, ParserMessage.id)
                    bound = tuple_(*cursor)
                    page = page.where(key < bound if sort == "newest" else key > bound)
                rows = (await db.scalars(page)).all()
                if not rows:
                    break
                cursor = (rows[-1].published_at, rows[-1].id)
                output = [result_data(row) for row in rows]
                await db.rollback()
                for row in output:
                    yield row

        return export_response(items(), format, run_id)

    async def remove_run_results(db, run_id, record_ids=None):
        await write_transaction(db)
        run = await require_row(db, ParserRun, run_id)
        if run.status in ACTIVE:
            raise HTTPException(409, "Спочатку зупиніть запуск")
        removed = await prune_results(db, utcnow(), run_id, record_ids)
        await db.commit()
        return {"deleted": removed}

    @router.delete("/runs/{run_id}/results")
    async def delete_results(run_id: int, db=Depends(get_db)):
        return await remove_run_results(db, run_id)

    @router.post("/runs/{run_id}/results/delete")
    async def delete_selected_results(run_id: int, data: ResultDeletion, db=Depends(get_db)):
        return await remove_run_results(db, run_id, sorted(set(data.record_ids)))

    @router.get("/storage")
    async def get_storage(db=Depends(get_db)):
        row = await db.get(ParserStorageSettings, 1)
        limits = StorageLimits(
            max_messages=row.max_messages, max_text_bytes=row.max_text_bytes, max_result_links=row.max_result_links,
        ) if row else StorageLimits()
        count, size, links = await storage_usage(db)
        return {**limits.model_dump(), "messages": count, "text_bytes": size, "result_links": links}

    @router.put("/storage")
    async def set_storage(data: StorageLimits, db=Depends(get_db)):
        await write_transaction(db)
        await prune_results(db, utcnow())
        count, size, links = await storage_usage(db)
        if count > data.max_messages or size > data.max_text_bytes or links > data.max_result_links:
            raise HTTPException(409, "Спочатку видаліть результати до потрібного ліміту")
        values = data.model_dump()
        stmt = insert(ParserStorageSettings).values(id=1, **values)
        await db.execute(stmt.on_conflict_do_update(index_elements=[ParserStorageSettings.id], set_=values))
        await db.commit()
        return values

    @router.post("/storage/prune")
    async def prune_storage(db=Depends(get_db)):
        await write_transaction(db)
        removed = await prune_results(db, utcnow())
        await db.commit()
        return {"deleted": removed}

    return router

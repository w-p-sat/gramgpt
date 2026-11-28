import asyncio
from hmac import compare_digest
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import func, or_, select, text, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import FileResponse, StreamingResponse

from automation_control import automation_allowed, emergency_latched
from chat_sync_service import SourceImportRequest, get_chat_catalog, import_source_references
from coordinator_service import account_coordinator
from mailing_media import available_media, media_path, media_usage, upload_media
from mailing_models import MailingMedia, MailingProfile, MailingRun, MailingSlot, MailingSourceApproval, MailingStorage
from mailing_rules import finish_mailing_runs
from mailing_service import (
    GROUPS, MailingOptions, PositiveID, SourceApprovalInput, create_mailing_run, get_options,
    prepare_material, utc_naive, validate_references,
)
from models import (
    CoordinatorTask, CoordinatorTaskActivity, PublicationPlan, RecruitingSourcePolicy, TelegramAccount, TelegramChat,
    TelegramSourcePermission,
)
from parser_api import stamp
from parser_exports import MEDIA_TYPES, csv_line, stream_xlsx
from parser_service import write_transaction
from publication_sources_api import require_approved_publication_source
from publication_plans_api import PlanStatus
from vacancy_api import utc_now


REPORT_COLUMNS = ("plan_id", "run_id", "profile_id", "chat_id", "account_id", "vacancy_id",
                  "dry_run", "status", "scheduled_at", "finished_at", "telegram_message_id")
ACTIVE = ("running", "paused")


class StartRequest(BaseModel):
    confirm_publish: StrictBool = False
    confirm_recruiters: StrictBool = False
    approval_token: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")


class CopyRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120)


class StorageRequest(BaseModel):
    max_bytes: int = Field(ge=1, le=2 * 1024**3, strict=True)


class OutcomeRequest(BaseModel):
    telegram_message_id: PositiveID


class ReportFilters(BaseModel):
    q: str | None = Field(None, max_length=120)
    run_id: Annotated[int, Field(gt=0, le=2**63 - 1)] | None = None
    profile_id: Annotated[int, Field(gt=0, le=2**63 - 1)] | None = None
    chat_id: Annotated[int, Field(ge=-(2**63), lt=0)] | None = None
    account_id: Annotated[int, Field(gt=0, le=2**63 - 1)] | None = None
    status: PlanStatus | None = None
    scheduled_from: AwareDatetime | None = None
    scheduled_until: AwareDatetime | None = None

    @model_validator(mode="after")
    def ordered_dates(self):
        if self.scheduled_from and self.scheduled_until and self.scheduled_from >= self.scheduled_until:
            raise ValueError("Кінець періоду має бути після початку")
        return self

    def conditions(self):
        fields = ((MailingSlot.run_id, self.run_id), (MailingRun.profile_id, self.profile_id),
                  (PublicationPlan.chat_id, self.chat_id), (PublicationPlan.account_id, self.account_id),
                  (PublicationPlan.status, self.status))
        conditions = [
            *(column == value for column, value in fields if value is not None),
            *([PublicationPlan.scheduled_at >= utc_naive(self.scheduled_from)] if self.scheduled_from else []),
            *([PublicationPlan.scheduled_at < utc_naive(self.scheduled_until)] if self.scheduled_until else []),
        ]
        if self.q and (query := self.q.strip().casefold()):
            conditions.append(or_(
                func.gramgpt_casefold(MailingProfile.name).contains(query, autoescape=True),
                func.gramgpt_casefold(MailingRun.snapshot["name"].as_string()).contains(query, autoescape=True),
                select(TelegramChat.telegram_chat_id).where(
                    TelegramChat.telegram_chat_id == PublicationPlan.chat_id,
                    func.gramgpt_casefold(TelegramChat.title).contains(query, autoescape=True),
                ).exists(),
                select(TelegramAccount.id).where(
                    TelegramAccount.id == PublicationPlan.account_id,
                    func.gramgpt_casefold(TelegramAccount.name).contains(query, autoescape=True),
                ).exists(),
            ))
        return conditions


class PagedReportFilters(ReportFilters):
    limit: int = Field(50, ge=1, le=200)
    offset: int = Field(0, ge=0, le=2**31 - 1)


class StatisticsFilters(PagedReportFilters):
    group: Literal["profile", "account", "source"] = "profile"


class ExportFilters(ReportFilters):
    format: Literal["csv", "xlsx"]


async def required(db, model, identity):
    if isinstance(identity, int) and not -(2**63) <= identity < 2**63:
        raise HTTPException(404, "Запис не знайдено")
    row = await db.get(model, identity)
    if row is None or (isinstance(row, MailingProfile) and row.archived_at):
        raise HTTPException(404, "Запис не знайдено")
    return row


def profile_data(row, run_status=None):
    return {"id": row.id, "revision": row.revision, "run_status": run_status,
            **get_options(row).model_dump(mode="json")}


def media_data(row):
    return {"id": row.id, "kind": row.kind, "size": row.size, "sha256": row.sha256,
            "uploaded_at": stamp(row.uploaded_at)}


def approval_data(chat_id, row, policy, permission):
    return {
        "chat_id": chat_id, "enabled": bool(row and row.enabled),
        "rules_reviewed_at": stamp(row.policy_updated_at) if row else None,
        "current_rules_at": stamp(policy.updated_at) if policy else None,
        "current": bool(row and row.enabled and permission and policy and row.policy_updated_at == policy.updated_at),
        "allow_photo": bool(row and row.allow_photo), "allow_video": bool(row and row.allow_video),
        "min_interval_minutes": row.min_interval_minutes if row else 60, "hours": row.hours if row else None,
    }


async def save_profile(db, row, options):
    await validate_references(db, options)
    row.name = options.name
    row.options = options.model_dump(mode="json", exclude={"name"})
    row.revision = uuid4().hex
    db.add(row)
    await db.commit()
    return profile_data(row)


async def run_counts(db, run_ids):
    if not run_ids:
        return {}
    rows = await db.execute(select(MailingSlot.run_id, PublicationPlan.status, func.count()).join(MailingSlot)
                            .where(MailingSlot.run_id.in_(run_ids)).group_by(MailingSlot.run_id, PublicationPlan.status))
    counts = {}
    for run_id, status, count in rows:
        counts.setdefault(run_id, {})[status] = count
    return counts


def run_data(row, counts):
    total = sum(counts.values())
    return {"id": row.id, "profile_id": row.profile_id, "status": row.status, "dry_run": row.dry_run,
            "created_at": stamp(row.created_at), "finished_at": stamp(row.finished_at),
            "options": row.snapshot, "counts": counts, "total": total,
            "processed": total - counts.get("planned", 0) - counts.get("processing", 0)}


def report_query():
    return (select(PublicationPlan, MailingSlot.run_id, MailingRun.profile_id)
            .join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id).join(MailingRun).join(MailingProfile))


def report_row(plan, run_id, profile_id):
    return {
        "plan_id": plan.id, "run_id": run_id, "profile_id": profile_id, "chat_id": plan.chat_id,
        "account_id": plan.account_id, "vacancy_id": plan.vacancy_id, "dry_run": plan.dry_run,
        "status": plan.status, "scheduled_at": stamp(plan.scheduled_at), "finished_at": stamp(plan.finished_at),
        "telegram_message_id": plan.telegram_message_id,
    }


def error_query():
    logged = (select(CoordinatorTaskActivity.task_id, CoordinatorTaskActivity.attempt, MailingSlot.run_id,
                     CoordinatorTask.publication_id.label("plan_id"), CoordinatorTaskActivity.error_category.label("category"),
                     CoordinatorTaskActivity.occurred_at)
              .join(CoordinatorTask).join(MailingSlot, MailingSlot.plan_id == CoordinatorTask.publication_id)
              .where(CoordinatorTaskActivity.error_category.is_not(None)))
    activity = (select(CoordinatorTaskActivity.task_id).join(CoordinatorTask)
                .where(CoordinatorTask.publication_id == PublicationPlan.id,
                       CoordinatorTaskActivity.error_category.is_not(None)).correlate(PublicationPlan).exists())
    unassigned = (select(*(
        column.label(name) for column, name in (
            (CoordinatorTask.id, "task_id"), (CoordinatorTask.attempts, "attempt"), (MailingSlot.run_id, "run_id"),
            (PublicationPlan.id, "plan_id"), (func.coalesce(CoordinatorTask.last_error, "publication_invalid"), "category"),
            (PublicationPlan.finished_at, "occurred_at"),
        )
    )).join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id)
                  .outerjoin(CoordinatorTask, CoordinatorTask.publication_id == PublicationPlan.id)
                  .where(PublicationPlan.status.in_(("failed", "review")), ~activity,
                         or_(CoordinatorTask.id.is_(None), CoordinatorTask.status != "running")))
    return union_all(logged, unassigned).subquery()


def mailing_router(get_db):
    router = APIRouter(prefix="/api/chat-mailings", tags=["chat mailings"])
    DB = Annotated[AsyncSession, Depends(get_db)]
    Limit = Annotated[int, Query(ge=1, le=200)]
    Offset = Annotated[int, Query(ge=0, le=2**31 - 1)]

    @router.get("/sources")
    async def sources(db: DB):
        return [chat for chat in await get_chat_catalog(db) if chat.chat_type in GROUPS]

    @router.post("/sources/import")
    async def import_sources(data: SourceImportRequest, db: DB):
        return await import_source_references(db, data.entries)

    @router.get("/sources/{chat_id}/approval")
    async def source_approval(chat_id: int, db: DB):
        await required(db, TelegramChat, chat_id)
        permission = await db.get(TelegramSourcePermission, (chat_id, "recruiting_publication"))
        return approval_data(chat_id, await db.get(MailingSourceApproval, chat_id),
                             await db.get(RecruitingSourcePolicy, chat_id), permission and permission.allowed)

    @router.put("/sources/{chat_id}/approval")
    async def approve_source(chat_id: int, data: SourceApprovalInput, db: DB):
        await write_transaction(db)
        chat = await required(db, TelegramChat, chat_id)
        if chat.chat_type not in GROUPS:
            raise HTTPException(422, "Кампанії підтримують групи й супергрупи")
        policy = (await require_approved_publication_source(db, chat_id) if data.enabled
                  else await db.get(RecruitingSourcePolicy, chat_id))
        if data.enabled and (data.rules_reviewed_at is None or utc_naive(data.rules_reviewed_at) != policy.updated_at):
            raise HTTPException(409, "Підтвердьте актуальну редакцію правил групи")
        row = await db.get(MailingSourceApproval, chat_id) or MailingSourceApproval(chat_id=chat_id)
        row.revision = uuid4().hex
        row.policy_updated_at = policy.updated_at if policy else utc_now()
        row.enabled, row.allow_photo, row.allow_video = data.enabled, data.allow_photo, data.allow_video
        row.min_interval_minutes = data.min_interval_minutes
        row.hours = data.hours.model_dump(mode="json") if data.hours else None
        db.add(row)
        await db.commit()
        return approval_data(chat_id, row, policy, data.enabled)

    @router.get("/profiles")
    async def profiles(db: DB, limit: Limit = 50, offset: Offset = 0,
                       q: Annotated[str, Query(max_length=120)] = "",
                       state: Literal["enabled", "disabled", "running", "paused"] | None = None):
        latest = select(MailingRun.status).where(MailingRun.profile_id == MailingProfile.id).order_by(
            MailingRun.id.desc(),
        ).limit(1).scalar_subquery()
        stmt = select(MailingProfile, latest).where(MailingProfile.archived_at.is_(None))
        if q.strip():
            stmt = stmt.where(func.gramgpt_casefold(MailingProfile.name).contains(q.strip().casefold(), autoescape=True))
        if state in ("enabled", "disabled"):
            stmt = stmt.where(MailingProfile.options["enabled"].as_boolean().is_(state == "enabled"))
        elif state:
            stmt = stmt.where(latest == state)
        rows = await db.execute(stmt.order_by(MailingProfile.id.desc()).limit(limit).offset(offset))
        return [profile_data(row, status) for row, status in rows]

    @router.post("/profiles", status_code=201)
    async def create_profile(data: MailingOptions, db: DB):
        await write_transaction(db)
        return await save_profile(db, MailingProfile(), data)

    @router.get("/profiles/{profile_id}")
    async def profile(profile_id: int, db: DB):
        return profile_data(await required(db, MailingProfile, profile_id))

    @router.put("/profiles/{profile_id}")
    async def edit_profile(profile_id: int, data: MailingOptions, db: DB):
        await write_transaction(db)
        row = await required(db, MailingProfile, profile_id)
        if not data.enabled or data.dry_run:
            active = select(MailingRun.id).where(MailingRun.profile_id == profile_id, MailingRun.status.in_(ACTIVE))
            if data.enabled:
                active = active.where(MailingRun.dry_run.is_(False))
            if await db.scalar(active.limit(1)):
                raise HTTPException(409, "Спочатку зупиніть активний запуск")
        return await save_profile(db, row, data)

    @router.post("/profiles/{profile_id}/copy", status_code=201)
    async def copy_profile(profile_id: int, data: CopyRequest, db: DB):
        await write_transaction(db)
        original = await required(db, MailingProfile, profile_id)
        options = MailingOptions.model_validate({**original.options, "name": data.name,
                                                 "enabled": False, "dry_run": True})
        return await save_profile(db, MailingProfile(), options)

    @router.delete("/profiles/{profile_id}", status_code=204)
    async def archive_profile(profile_id: int, db: DB):
        await write_transaction(db)
        row = await required(db, MailingProfile, profile_id)
        await finish_mailing_runs(db, utc_now())
        if await db.scalar(select(MailingRun.id).where(MailingRun.profile_id == profile_id,
                                                       MailingRun.status.in_(ACTIVE)).limit(1)):
            raise HTTPException(409, "Спочатку зупиніть кампанію")
        row.archived_at = utc_now()
        await db.commit()
        return Response(status_code=204)

    @router.get("/profiles/{profile_id}/preview")
    async def preview(profile_id: int, chat_id: int, db: DB):
        row = await required(db, MailingProfile, profile_id)
        if chat_id not in row.options["chat_ids"]:
            raise HTTPException(404, "Група поза профілем")
        return await prepare_material(db, row, account_coordinator, [chat_id])

    @router.post("/profiles/{profile_id}/simulate")
    async def simulate(profile_id: int, db: DB):
        row = await required(db, MailingProfile, profile_id)
        return await prepare_material(db, row, account_coordinator, row.options["chat_ids"])

    @router.post("/profiles/{profile_id}/start", status_code=201)
    async def start(profile_id: int, data: StartRequest, db: DB):
        await write_transaction(db)
        row = await required(db, MailingProfile, profile_id)
        options = get_options(row)
        await finish_mailing_runs(db, utc_now())
        if not options.enabled or await db.scalar(select(emergency_latched())):
            raise HTTPException(409, "Кампанія вимкнена або діє аварійна зупинка")
        if await db.scalar(select(MailingRun.id).where(MailingRun.profile_id == profile_id,
                                                       MailingRun.status.in_(ACTIVE)).limit(1)):
            raise HTTPException(409, "Кампанія вже має активний запуск")
        material = await prepare_material(db, row, account_coordinator, options.chat_ids)
        if not material["eligible"]:
            raise HTTPException(409, {"sources": material["sources"]})
        if not options.dry_run and (
            not data.confirm_publish or not data.confirm_recruiters or not data.approval_token
            or not compare_digest(data.approval_token, material["approval_token"])
            or not await db.scalar(select(automation_allowed()))
        ):
            raise HTTPException(409, "Потрібні актуальний перегляд, підтвердження та ввімкнена автоматизація")
        run = await create_mailing_run(db, row, material, data.confirm_recruiters)
        return run_data(run, {"planned": len(options.chat_ids)})

    @router.get("/media")
    async def list_media(db: DB, limit: Limit = 50, offset: Offset = 0):
        return [media_data(row) for row in await db.scalars(select(MailingMedia).order_by(
            MailingMedia.uploaded_at.desc(), MailingMedia.id,
        ).limit(limit).offset(offset))]

    @router.post("/media", status_code=201)
    async def upload(request: Request, db: DB):
        return media_data(await upload_media(db, request))

    @router.get("/media/{media_id}/metadata")
    async def read_media_metadata(media_id: str, db: DB):
        return media_data(await required(db, MailingMedia, media_id))

    @router.get("/media/{media_id}")
    async def download(media_id: str, db: DB):
        row = await required(db, MailingMedia, media_id)
        if not await asyncio.to_thread(available_media, row):
            raise HTTPException(404, "Вкладення недоступне")
        return FileResponse(media_path(row), headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @router.delete("/media/{media_id}", status_code=204)
    async def delete_media(media_id: str, db: DB):
        await write_transaction(db)
        row = await required(db, MailingMedia, media_id)
        if await db.scalar(select(MailingProfile.id).where(
            MailingProfile.archived_at.is_(None), MailingProfile.options["media_id"].as_string() == media_id,
        ).limit(1)) or await db.scalar(select(MailingSlot.plan_id).where(
            MailingSlot.media_id == media_id,
        ).join(PublicationPlan).where(PublicationPlan.status.in_(("planned", "processing"))).limit(1)):
            raise HTTPException(409, "Вкладення використовується")
        await db.execute(update(MailingSlot).where(MailingSlot.media_id == media_id).values(media_id=None))
        path = media_path(row)
        await asyncio.to_thread(path.unlink, missing_ok=True)
        await db.delete(row)
        await db.commit()
        return Response(status_code=204)

    @router.get("/storage")
    async def storage(db: DB):
        used, maximum = await media_usage(db)
        return {"used_bytes": used, "max_bytes": maximum}

    @router.put("/storage")
    async def set_storage(data: StorageRequest, db: DB):
        await write_transaction(db)
        used, _ = await media_usage(db)
        if data.max_bytes < used:
            raise HTTPException(409, "Ліміт нижчий за поточний обсяг")
        row = await db.get(MailingStorage, 1) or MailingStorage(id=1)
        row.max_bytes = data.max_bytes
        db.add(row)
        await db.commit()
        return {"used_bytes": used, "max_bytes": data.max_bytes}

    @router.get("/runs")
    async def runs(db: DB, profile_id: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
                   limit: Limit = 50, offset: Offset = 0):
        await db.execute(text("BEGIN"))
        stmt = select(MailingRun)
        if profile_id is not None:
            stmt = stmt.where(MailingRun.profile_id == profile_id)
        rows = (await db.scalars(stmt.order_by(MailingRun.id.desc()).limit(limit).offset(offset))).all()
        counts = await run_counts(db, [row.id for row in rows])
        return [run_data(row, counts.get(row.id, {})) for row in rows]

    @router.get("/runs/{run_id}")
    async def run(run_id: int, db: DB):
        await db.execute(text("BEGIN"))
        row = await required(db, MailingRun, run_id)
        return run_data(row, (await run_counts(db, [run_id])).get(run_id, {}))

    @router.get("/runs/{run_id}/tasks")
    async def tasks(run_id: int, db: DB, limit: Limit = 50, offset: Offset = 0):
        await required(db, MailingRun, run_id)
        rows = await db.execute(report_query().where(MailingSlot.run_id == run_id)
                                .order_by(PublicationPlan.id).limit(limit).offset(offset))
        return [report_row(*row) for row in rows]

    @router.get("/calendar")
    async def calendar(filters: Annotated[PagedReportFilters, Query()], db: DB):
        rows = await db.execute(report_query().where(*filters.conditions())
                                .order_by(PublicationPlan.scheduled_at, PublicationPlan.id)
                                .limit(filters.limit).offset(filters.offset))
        return [report_row(*row) for row in rows]

    @router.post("/runs/{run_id}/{action}")
    async def control(run_id: int, action: Literal["pause", "resume", "stop"], db: DB):
        await write_transaction(db)
        await finish_mailing_runs(db, utc_now())
        row = await required(db, MailingRun, run_id)
        if action == "pause" and row.status == "running":
            row.status = "paused"
        elif action == "resume" and row.status == "paused":
            allowed = select(~emergency_latched()) if row.dry_run else select(automation_allowed())
            if not await db.scalar(allowed):
                raise HTTPException(409, "Діє глобальне блокування")
            row.status = "running"
        elif action == "stop" and row.status in ACTIVE:
            row.status, row.finished_at = "stopped", utc_now()
            ids = select(MailingSlot.plan_id).where(MailingSlot.run_id == run_id)
            await db.execute(update(PublicationPlan).where(
                PublicationPlan.id.in_(ids), PublicationPlan.status == "planned",
            ).values(status="cancelled", finished_at=row.finished_at))
            await db.execute(update(CoordinatorTask).where(
                CoordinatorTask.publication_id.in_(ids), CoordinatorTask.status == "pending",
            ).values(status="failed", last_error="task_cancelled", finished_at=row.finished_at))
        else:
            raise HTTPException(409, "Перехід стану недоступний")
        await db.commit()
        return run_data(row, (await run_counts(db, [run_id])).get(run_id, {}))

    @router.post("/plans/{plan_id}/confirm-outcome")
    async def confirm_outcome(plan_id: int, data: OutcomeRequest, db: DB):
        await write_transaction(db)
        await required(db, MailingSlot, plan_id)
        plan = await required(db, PublicationPlan, plan_id)
        if plan.status != "review":
            raise HTTPException(409, "Завдання не очікує перевірки")
        plan.telegram_message_id = data.telegram_message_id
        plan.status, plan.finished_at = "published", utc_now()
        await db.commit()
        return {"plan_id": plan_id, "status": plan.status, "telegram_message_id": plan.telegram_message_id}

    @router.get("/statistics")
    async def statistics(filters: Annotated[StatisticsFilters, Query()], db: DB):
        field = {"profile": MailingRun.profile_id, "account": PublicationPlan.account_id,
                 "source": PublicationPlan.chat_id}[filters.group]
        conditions = filters.conditions()
        ids = (select(field.label("identity")).select_from(PublicationPlan).join(MailingSlot).join(MailingRun).join(MailingProfile)
               .where(*conditions)
               .group_by(field).order_by(field).limit(filters.limit).offset(filters.offset).subquery())
        rows = await db.execute(select(field, PublicationPlan.status, func.count()).select_from(PublicationPlan)
                                .join(MailingSlot).join(MailingRun).join(MailingProfile)
                                .join(ids, field.is_not_distinct_from(ids.c.identity))
                                .where(*conditions)
                                .group_by(field, PublicationPlan.status).order_by(field, PublicationPlan.status))
        result = {}
        for identity, status, count in rows:
            result.setdefault(identity, {})[status] = count
        return [{"id": identity, "counts": counts} for identity, counts in result.items()]

    @router.get("/errors")
    async def errors(db: DB, run_id: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
                     limit: Limit = 50, offset: Offset = 0):
        journal = error_query()
        stmt = select(journal)
        if run_id is not None:
            stmt = stmt.where(journal.c.run_id == run_id)
        rows = await db.execute(stmt.order_by(journal.c.occurred_at.desc(), journal.c.plan_id.desc())
                                .limit(limit).offset(offset))
        return [{**row._mapping, "occurred_at": stamp(row.occurred_at)} for row in rows]

    @router.get("/reports")
    async def report(filters: Annotated[ExportFilters, Query()], db: DB):
        format = filters.format
        conditions = filters.conditions()

        async def rows():
            last_id = 0
            while True:
                stmt = report_query().where(PublicationPlan.id > last_id, *conditions)
                records = (await db.execute(stmt.order_by(PublicationPlan.id).limit(500))).all()
                if not records:
                    return
                for row in records:
                    yield report_row(*row)
                last_id = records[-1][0].id

        async def csv_rows():
            yield "\ufeff" + csv_line(REPORT_COLUMNS)
            async for row in rows():
                yield csv_line(row[key] for key in REPORT_COLUMNS)

        content = csv_rows() if format == "csv" else stream_xlsx(rows(), REPORT_COLUMNS, sheet_name="Chat Mailings")
        return StreamingResponse(content, media_type=MEDIA_TYPES[format],
                                 headers={"Content-Disposition": f"attachment; filename=chat-mailings.{format}"})

    return router

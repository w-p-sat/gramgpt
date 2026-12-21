import asyncio
import mailing_topics
import re
from datetime import timedelta
from hmac import compare_digest
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import String, and_, cast, delete, func, or_, select, text, union_all, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import FileResponse, StreamingResponse

from account_antispam import account_statuses, antispam_blocked
from automation_control import account_restricted, automation_allowed, emergency_latched
from chat_sync_service import SourceImportRequest, get_chat_catalog, import_source_references, normalize_source_reference
from coordinator_service import account_coordinator
from mailing_media import available_media, media_path, media_usage, upload_media
from mailing_languages import GroupLanguage, analyze_group, detect_language, group_language_expression
from mailing_models import (
    MailingAssignment, MailingDialoguePreset, MailingExcludedGroup, MailingGroupLanguage, MailingGroupTopic,
    MailingImportReference,
    MailingMedia, MailingProfile, MailingPublicationMaterial,
    MailingRun, MailingSlot, MailingSourceApproval, MailingStorage,
)
from mailing_rules import exclude_mailing_sources, finish_mailing_runs, mailing_plan_current
from publication_rules import current_publication
from mailing_groups import schedule_check, set_category
from mailing_library import review_verifications, sync_library_vacancies
from mailing_account_groups import add_account_group_routes
from mailing_account_state import add_account_state_routes
from mailing_approvals import add_approval_routes
from mailing_dashboard import add_dashboard_routes
from mailing_group_language import add_language_routes
from mailing_preparation import CAMPAIGN_LIMIT, add_preparation_routes, source_reasons
from mailing_stats import add_stats_routes
from mailing_service import (
    ChatID, DIALOGUE_PRESETS, GROUPS, MailingOptions, PositiveID, SourceApprovalInput, create_mailing_run, get_options,
    prepare_material, utc_naive, validate_references,
)
from models import (
    CoordinatorTask, CoordinatorTaskActivity, PublicationDraft, PublicationPlan, RecruitingSourcePolicy, TelegramAccount, TelegramAccountChat, TelegramChat,
    TelegramChatTopic, TelegramSourcePermission, Vacancy,
)
from parser_api import stamp
from parser_exports import MEDIA_TYPES, csv_line, stream_xlsx
from parser_service import allowed_source, write_transaction
from publication_sources_api import require_approved_publication_source
from publication_plans_api import PlanStatus
from mailing_formats import format_mailing_text
from telegram_service import (
    DialogSyncError, find_own_publications, recruiting_publication_is_missing, telegram_read_retry_after,
)

RECONCILE_PAUSE = 1.5     # пауза між читаннями історії груп під час звірки
RECONCILE_LIMIT = 20      # найбільше публікацій за один запуск звірки
from vacancy_api import is_current_vacancy, utc_now


REPORT_COLUMNS = ("plan_id", "run_id", "profile_id", "chat_id", "account_id", "vacancy_id",
                  "dry_run", "status", "scheduled_at", "finished_at", "telegram_message_id", "deleted_confirmed_at")
ACTIVE = ("running", "paused")
ExclusionReason = Literal["ads_forbidden", "consent_revoked", "access_lost", "removed", "blocked", "manual"]


class ExclusionInput(SourceImportRequest):
    reason: ExclusionReason = "manual"


def exclusion_query(q, reason):
    statement = select(MailingExcludedGroup, TelegramChat).join(
        TelegramChat, TelegramChat.telegram_chat_id == MailingExcludedGroup.chat_id,
    )
    if q.strip():
        needle = q.strip().casefold().removeprefix("@")
        statement = statement.where(or_(
            func.gramgpt_casefold(TelegramChat.title).contains(needle, autoescape=True),
            func.gramgpt_casefold(TelegramChat.username).contains(needle, autoescape=True),
            cast(TelegramChat.telegram_chat_id, String).contains(needle, autoescape=True),
        ))
    if reason:
        statement = statement.where(MailingExcludedGroup.reason == reason)
    return statement.order_by(MailingExcludedGroup.created_at.desc(), MailingExcludedGroup.chat_id)


class StartRequest(BaseModel):
    confirm_publish: StrictBool = False
    confirm_recruiters: StrictBool = False
    approval_token: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    approved_materials: list[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = Field(default_factory=list, max_length=100)


class CopyRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120)


class MembershipCatalogQuery(BaseModel):
    account_ids: list[PositiveID] = Field(max_length=5000)
    q: str = Field("", max_length=120)
    limit: int = Field(50, ge=1, le=200)
    offset: int = Field(0, ge=0, le=2**31 - 1)


class GroupSelectionQuery(BaseModel):
    mode: Literal["all", "filtered", "approved"]
    scope: Literal["all", "groups", "memberships", "selected", "delivered", "failed"] = "all"
    q: str = Field("", max_length=120)
    account_ids: list[PositiveID] = Field(default_factory=list, max_length=5000)
    selected: list[ChatID] = Field(default_factory=list, max_length=CAMPAIGN_LIMIT)
    extra_materials: int = Field(0, ge=0, lt=CAMPAIGN_LIMIT)


class GroupLanguageInput(BaseModel):
    language: GroupLanguage | None


class GroupTopicInput(BaseModel):
    topic_id: Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)] | None


class MaterialLanguageInput(BaseModel):
    texts: list[Annotated[str, Field(max_length=4096)]] = Field(max_length=200)


def catalog_filter(stmt, q):
    if term := q.strip().casefold().removeprefix("@"):
        stmt = stmt.where(or_(
            func.gramgpt_casefold(TelegramChat.title).contains(term, autoescape=True),
            func.gramgpt_casefold(TelegramChat.username).contains(term, autoescape=True),
            cast(TelegramChat.telegram_chat_id, String).contains(term, autoescape=True),
        ))
    return stmt


def catalog_group_scope(stmt, scope, account_ids=()):
    if scope == "memberships":
        stmt = stmt.where(select(TelegramAccountChat.account_id).where(
            TelegramAccountChat.telegram_chat_id == TelegramChat.telegram_chat_id,
            TelegramAccountChat.account_id.in_(account_ids), TelegramAccountChat.active.is_(True),
        ).exists())
    if scope in ("delivered", "failed"):
        states = ("published",) if scope == "delivered" else ("failed", "review")
        stmt = stmt.where(select(PublicationPlan.id).join(MailingSlot).where(
            PublicationPlan.chat_id == TelegramChat.telegram_chat_id,
            PublicationPlan.status.in_(states), PublicationPlan.dry_run.is_(False),
        ).exists())
    return stmt


class DialoguePresetInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    base_preset: Literal["recruiter", "brief", "friendly", "advisor", "consented_intake"]
    instruction: str = Field(min_length=1, max_length=1000)


def dialogue_preset_data(row):
    return {"id": row.id, "name": row.name, "base_preset": row.base_preset,
            "instruction": row.instruction, "updated_at": stamp(row.updated_at)}


class StorageRequest(BaseModel):
    max_bytes: int = Field(ge=1, le=2 * 1024**3, strict=True)


class OutcomeRequest(BaseModel):
    telegram_message_id: PositiveID


class DeletionVerification(BaseModel):
    confirm: StrictBool = False


class MailingCountryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    country: str | None = Field(max_length=100)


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
            "created_at": stamp(row.created_at), "updated_at": stamp(row.updated_at),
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
        "allow_document": bool(row and row.allow_document),
        "allow_sticker": bool(row and row.allow_sticker),
        "min_interval_minutes": row.min_interval_minutes if row else 60, "hours": row.hours if row else None,
    }


async def save_profile(db, row, options, *, copy_imports=()):
    await validate_references(db, options)
    if options.library_materials:
        catalog = func.json_each(MailingProfile.options, "$.library_materials").table_valued("value", joins_implicitly=True)
        material_ids = [item.id for item in options.library_materials]
        for start in range(0, len(material_ids), 500):
            batch = material_ids[start:start + 500]
            duplicate = select(MailingProfile.id).select_from(MailingProfile, catalog).where(
                MailingProfile.id != row.id, func.json_extract(catalog.c.value, "$.id").in_(batch),
            )
            historic = select(MailingRun.profile_id).join(MailingSlot, MailingSlot.run_id == MailingRun.id).join(
                MailingPublicationMaterial, MailingPublicationMaterial.plan_id == MailingSlot.plan_id,
            ).where(MailingRun.profile_id != row.id, MailingPublicationMaterial.material_id.in_(batch))
            if await db.scalar(duplicate.union_all(historic).limit(1)) is not None:
                raise HTTPException(409, "Ідентифікатор матеріалу належить іншій кампанії")
    now = utc_now()
    review_verifications((row.options or {}).get("library_materials"), options.library_materials, now)
    await sync_library_vacancies(db, options.library_materials, now)
    row.name = options.name
    row.options = options.model_dump(mode="json", exclude={"name"})
    row.revision = uuid4().hex
    row.updated_at = utc_now()
    if row.id is None:
        row.created_at = row.updated_at
    db.add(row)
    if copy_imports:
        await db.flush()
        db.add_all(MailingImportReference(
            profile_id=row.id, reference=item.reference, status=item.status, reason=item.reason,
            chat_id=item.chat_id, created_at=row.created_at, updated_at=row.updated_at,
        ) for item in copy_imports)
    await db.commit()
    return profile_data(row)


async def run_counts(db, run_ids):
    if not run_ids:
        return {}
    rows = await db.execute(select(MailingSlot.run_id, PublicationPlan.status, func.count(),
                                   func.count(MailingSlot.deleted_confirmed_at)).join(MailingSlot)
                            .where(MailingSlot.run_id.in_(run_ids)).group_by(MailingSlot.run_id, PublicationPlan.status))
    counts = {}
    for run_id, status, count, deleted in rows:
        values = counts.setdefault(run_id, {})
        values[status] = count
        if deleted:
            values["confirmed_deleted"] = values.get("confirmed_deleted", 0) + deleted
    return counts


def run_data(row, counts):
    total = sum(counts.values()) - counts.get("confirmed_deleted", 0)
    return {"id": row.id, "profile_id": row.profile_id, "status": row.status, "dry_run": row.dry_run,
            "created_at": stamp(row.created_at), "finished_at": stamp(row.finished_at),
            "options": row.snapshot, "counts": counts, "total": total,
            "processed": total - counts.get("planned", 0) - counts.get("processing", 0)}


def report_query():
    return (select(PublicationPlan, MailingSlot.run_id, MailingRun.profile_id, MailingSlot.deleted_confirmed_at)
            .join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id).join(MailingRun).join(MailingProfile))


def report_row(plan, run_id, profile_id, deleted_confirmed_at):
    return {
        "plan_id": plan.id, "run_id": run_id, "profile_id": profile_id, "chat_id": plan.chat_id,
        "account_id": plan.account_id, "vacancy_id": plan.vacancy_id, "dry_run": plan.dry_run,
        "status": plan.status, "scheduled_at": stamp(plan.scheduled_at), "finished_at": stamp(plan.finished_at),
        "telegram_message_id": plan.telegram_message_id,
        "deleted_confirmed_at": stamp(deleted_confirmed_at),
    }


def natural_key(name):
    """Chat-2 перед Chat-10: числа в назві порівнюються як числа."""
    return [(0, int(part), "") if part.isdigit() else (1, 0, part.casefold())
            for part in re.split(r"(\d+)", name or "") if part]


def telegram_links(chat_id, username, message_id):
    if username:
        return f"https://t.me/{username}", f"https://t.me/{username}/{message_id}" if message_id else None
    text = str(chat_id)
    internal = text[4:] if text.startswith("-100") else None
    return None, f"https://t.me/c/{internal}/{message_id}" if internal and message_id else None


async def resume_run(db, run, now):
    """Відновлення після паузи: невиконані публікації зсуваються на тривалість паузи (порядок, інтервали й
    вікно надсилання зберігаються), потім звіряються з чинними умовами.

    Опубліковані й ті, що чекають звірки, не змінюються й не надсилаються повторно. Публікації, що не пройдуть
    перевірку актуальності матеріалу чи погодження групи, координатор позначить «не надіслано» без спроби;
    публікації обмеженого акаунта чекають і не передаються іншим акаунтам.
    """
    plans = select(MailingSlot.plan_id).where(MailingSlot.run_id == run.id).scalar_subquery()
    planned = (PublicationPlan.id.in_(plans), PublicationPlan.status == "planned")
    earliest = await db.scalar(select(func.min(PublicationPlan.scheduled_at)).where(*planned))
    if earliest is None:
        return {"shifted_seconds": 0, "planned": 0, "not_current": 0, "account_blocked": 0}
    # Для паузи без зафіксованого початку (до міграції) — зсув лише прострочених на момент відновлення.
    shift = now - run.paused_at if run.paused_at else max(timedelta(0), now - earliest)
    shift = max(shift, timedelta(0))
    if shift:
        for plan, slot in (await db.execute(select(PublicationPlan, MailingSlot).join(
                MailingSlot, MailingSlot.plan_id == PublicationPlan.id).where(*planned))).all():
            plan.scheduled_at += shift
            slot.expires_at += shift
        await db.flush()
    total = await db.scalar(select(func.count()).select_from(PublicationPlan).where(*planned))
    not_current = await db.scalar(select(func.count()).select_from(PublicationPlan).where(
        *planned, ~and_(current_publication(now), mailing_plan_current(now))))
    blocked = await db.scalar(select(func.count()).select_from(PublicationPlan).join(
        MailingAssignment, (MailingAssignment.run_id == run.id) & (MailingAssignment.chat_id == PublicationPlan.chat_id),
    ).where(*planned, or_(antispam_blocked(MailingAssignment.account_id),
                          account_restricted(MailingAssignment.account_id, now))))
    return {"shifted_seconds": int(shift.total_seconds()), "planned": total, "not_current": not_current,
            "account_blocked": blocked}


async def run_journal(db, run_id):
    """Публікації запуску, згруповані за акаунтами в числовому порядку назв."""
    assigned = MailingAssignment.account_id
    rows = (await db.execute(select(
        PublicationPlan, MailingSlot.failure_reason, MailingSlot.telegram_error, MailingSlot.check_state,
        MailingSlot.deleted_confirmed_at, MailingSlot.reconcile_result, func.coalesce(MailingSlot.topic_id, MailingGroupTopic.topic_id),
        TelegramChat.title, TelegramChat.username, MailingPublicationMaterial.name, assigned,
    ).join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id)
     .outerjoin(MailingGroupTopic, MailingGroupTopic.chat_id == PublicationPlan.chat_id)
     .outerjoin(TelegramChat, TelegramChat.telegram_chat_id == PublicationPlan.chat_id)
     .outerjoin(MailingPublicationMaterial, MailingPublicationMaterial.plan_id == PublicationPlan.id)
     .outerjoin(MailingAssignment, (MailingAssignment.run_id == MailingSlot.run_id)
                & (MailingAssignment.chat_id == PublicationPlan.chat_id))
     .where(MailingSlot.run_id == run_id))).all()
    groups = dict((await db.execute(select(MailingAssignment.account_id, func.count()).where(
        MailingAssignment.run_id == run_id, MailingAssignment.account_id.is_not(None),
    ).group_by(MailingAssignment.account_id))).all())
    ids = {plan.account_id or account for plan, *_, account in rows} | set(groups)
    ids.discard(None)
    names = dict((await db.execute(select(TelegramAccount.id, TelegramAccount.name).where(
        TelegramAccount.id.in_(ids)))).all()) if ids else {}
    statuses = await account_statuses(db, ids) if ids else {}
    # Назва гілки форуму поруч із назвою групи; звичайні групи відображаються як раніше.
    topic_titles = {}
    forum_chats = {row[0].chat_id for row in rows if row[6] is not None}
    if forum_chats:
        topic_titles = {(chat_id, topic_id): title for chat_id, topic_id, title in (await db.execute(select(
            TelegramChatTopic.chat_id, TelegramChatTopic.topic_id, TelegramChatTopic.title,
        ).where(TelegramChatTopic.chat_id.in_(forum_chats)))).all()}
    accounts = {}
    for plan, failure, telegram_error, check, deleted, reconcile_result, topic_id, title, username, material, account in rows:
        owner = plan.account_id or account
        group_link, message_link = telegram_links(plan.chat_id, username, plan.telegram_message_id)
        entry = accounts.setdefault(owner, {"rows": []})
        entry["rows"].append({
            "plan_id": plan.id, "chat_id": plan.chat_id, "title": title, "username": username,
            "group_link": group_link, "material": material, "scheduled_at": stamp(plan.scheduled_at),
            "started_at": stamp(plan.started_at), "finished_at": stamp(plan.finished_at), "status": plan.status,
            "dry_run": plan.dry_run, "failure_reason": failure, "telegram_error": telegram_error,
            "telegram_message_id": plan.telegram_message_id,
            "message_link": message_link if plan.status == "published" and not plan.dry_run else None,
            "check_state": check, "deleted_confirmed_at": stamp(deleted), "account_id": plan.account_id,
            # Невдала публікація без спроби надсилання (час минув або умови змінилися) — «пропущено».
            "attempted": plan.started_at is not None, "reconcile_result": reconcile_result,
            "topic_id": topic_id, "topic_title": topic_titles.get((plan.chat_id, topic_id)),
        })
    for owner in groups:
        accounts.setdefault(owner, {"rows": []})
    result = []
    for owner, entry in accounts.items():
        entry["rows"].sort(key=lambda item: (item["scheduled_at"] or "", item["plan_id"]))
        statuses_of = [item["status"] for item in entry["rows"]]
        result.append({
            "account_id": owner, "name": names.get(owner) if owner else None,
            "account_status": statuses.get(owner), "groups": groups.get(owner, 0),
            "published": statuses_of.count("published"),
            "failed": sum(item["status"] == "failed" and item["attempted"] for item in entry["rows"]),
            "skipped": sum(item["status"] == "failed" and not item["attempted"] for item in entry["rows"]),
            "queued": statuses_of.count("planned") + statuses_of.count("processing"),
            "review": statuses_of.count("review"), "simulated": statuses_of.count("simulated"),
            "rows": entry["rows"],
        })
    result.sort(key=lambda item: (item["account_id"] is None, natural_key(item["name"] or ""), item["account_id"] or 0))
    return result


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

    @router.get("/dialogue-presets")
    async def dialogue_presets():
        return [{"id": key, "label": label} for key, label in DIALOGUE_PRESETS.items()]

    @router.patch("/accounts/{account_id}/country")
    async def label_account_country(account_id: int, data: MailingCountryInput, db: DB):
        country = data.country or None
        found = await db.scalar(update(TelegramAccount).where(TelegramAccount.id == account_id)
                                .values(mailing_country=country).returning(TelegramAccount.id))
        if found is None:
            raise HTTPException(404, "Акаунт не знайдено")
        await db.commit()
        return {"account_id": found, "country": country}

    @router.get("/accounts/diagnostics")
    async def account_diagnostics(
        db: DB, account_ids: Annotated[list[Annotated[int, Field(gt=0, lt=2**63)]], Query(min_length=1, max_length=100)],
    ):
        accounts = (await db.execute(select(TelegramAccount.id, TelegramAccount.phone)
                                    .where(TelegramAccount.id.in_(account_ids)))).all()
        running = set(await db.scalars(select(CoordinatorTask.account_id).where(
            CoordinatorTask.account_id.in_(account_ids), CoordinatorTask.status == "running",
        )))
        ordered = select(
            CoordinatorTask.account_id, CoordinatorTask.last_error, CoordinatorTask.finished_at,
            func.row_number().over(
                partition_by=CoordinatorTask.account_id, order_by=CoordinatorTask.id.desc(),
            ).label("position"),
        ).where(CoordinatorTask.account_id.in_(account_ids), CoordinatorTask.last_error.is_not(None)).subquery()
        failures = {row.account_id: row for row in await db.execute(select(ordered).where(ordered.c.position == 1))}
        now = utc_now()
        blocked = dict((await db.execute(select(CoordinatorTask.account_id, func.max(CoordinatorTask.available_at))
            .where(CoordinatorTask.account_id.in_(account_ids), CoordinatorTask.status == "pending",
                   CoordinatorTask.available_at > now, CoordinatorTask.last_error.in_(("rate_limit", "flood_wait", "slow_mode")))
            .group_by(CoordinatorTask.account_id))).all())
        result = []
        for identity, phone in accounts:
            limits = [item for item in (blocked.get(identity),) if item is not None]
            seconds = telegram_read_retry_after(phone)
            if seconds:
                limits.append(now + timedelta(seconds=seconds))
            failure = failures.get(identity)
            result.append({"account_id": identity, "busy": identity in running,
                           "blocked_until": stamp(max(limits)) if limits else None,
                           "last_error": failure.last_error if failure else None,
                           "last_error_at": stamp(failure.finished_at) if failure else None})
        return result

    @router.get("/dialogue-presets/custom")
    async def custom_presets(db: DB, limit: Limit = 50, offset: Offset = 0):
        rows = await db.scalars(select(MailingDialoguePreset).where(MailingDialoguePreset.archived_at.is_(None))
                                .order_by(MailingDialoguePreset.id.desc()).limit(limit).offset(offset))
        return [dialogue_preset_data(row) for row in rows]

    @router.post("/dialogue-presets/custom", status_code=201)
    async def create_dialogue_preset(data: DialoguePresetInput, db: DB):
        row = MailingDialoguePreset(**data.model_dump(), updated_at=utc_now())
        db.add(row)
        await db.commit()
        return dialogue_preset_data(row)

    @router.put("/dialogue-presets/custom/{preset_id}")
    async def edit_dialogue_preset(preset_id: int, data: DialoguePresetInput, db: DB):
        result = await db.scalar(update(MailingDialoguePreset).where(
            MailingDialoguePreset.id == preset_id, MailingDialoguePreset.archived_at.is_(None),
        ).values(**data.model_dump(), updated_at=utc_now()).returning(MailingDialoguePreset))
        if result is None:
            raise HTTPException(404, "AI-пресет не знайдено")
        await db.commit()
        return dialogue_preset_data(result)

    @router.delete("/dialogue-presets/custom/{preset_id}", status_code=204)
    async def archive_dialogue_preset(preset_id: int, db: DB):
        archived = await db.scalar(update(MailingDialoguePreset).where(
            MailingDialoguePreset.id == preset_id, MailingDialoguePreset.archived_at.is_(None),
        ).values(archived_at=utc_now()).returning(MailingDialoguePreset.id))
        if archived is None:
            raise HTTPException(404, "AI-пресет не знайдено")
        await db.commit()
        return Response(status_code=204)

    @router.get("/sources")
    async def sources(db: DB, limit: Limit = 200, offset: Offset = 0):
        ids = await db.scalars(select(TelegramChat.telegram_chat_id).where(TelegramChat.chat_type.in_(GROUPS))
                               .order_by(TelegramChat.title, TelegramChat.telegram_chat_id).limit(limit).offset(offset))
        return await get_chat_catalog(db, list(ids))

    @router.get("/sources/page")
    async def source_page(
        db: DB, scope: Literal["all", "groups", "memberships"] = "all",
        q: Annotated[str, Query(max_length=120)] = "", limit: Limit = 50, offset: Offset = 0,
        chat_ids: Annotated[list[Annotated[int, Field(ge=-(2**63), lt=0)]] | None, Query(max_length=100)] = None,
        account_ids: Annotated[list[Annotated[int, Field(gt=0, lt=2**63)]] | None, Query(max_length=100)] = None,
    ):
        types = (*GROUPS, "channel") if scope == "all" else GROUPS
        stmt = select(TelegramChat.telegram_chat_id).where(TelegramChat.chat_type.in_(types))
        stmt = catalog_group_scope(stmt, scope, account_ids or [])
        if chat_ids is not None:
            stmt = stmt.where(TelegramChat.telegram_chat_id.in_(chat_ids))
        stmt = catalog_filter(stmt, q)
        ids = await db.scalars(stmt.order_by(TelegramChat.title, TelegramChat.telegram_chat_id).limit(limit).offset(offset))
        return await get_chat_catalog(db, list(ids))

    @router.get("/sources/history")
    async def source_history(
        db: DB, state: Literal["delivered", "failed"], q: Annotated[str, Query(max_length=120)] = "",
        limit: Limit = 50, offset: Offset = 0,
    ):
        stmt = catalog_group_scope(select(TelegramChat).where(TelegramChat.chat_type.in_(GROUPS)), state)
        stmt = catalog_filter(stmt, q)
        rows = await db.scalars(stmt.order_by(TelegramChat.title, TelegramChat.telegram_chat_id).limit(limit).offset(offset))
        return [{"telegram_chat_id": row.telegram_chat_id, "title": row.title,
                 "username": row.username, "chat_type": row.chat_type} for row in rows]

    @router.post("/sources/memberships")
    async def membership_catalog(data: MembershipCatalogQuery, db: DB):
        return await source_page(db, scope="memberships", q=data.q, limit=data.limit, offset=data.offset,
                                 chat_ids=None, account_ids=data.account_ids)

    @router.post("/sources/selection")
    async def group_selection(data: GroupSelectionQuery, db: DB):
        selected = set(data.selected)
        capacity = max(0, CAMPAIGN_LIMIT - data.extra_materials - len(selected))
        stmt = select(TelegramChat.telegram_chat_id).where(
            TelegramChat.chat_type.in_(GROUPS), TelegramChat.telegram_chat_id < 0,
            TelegramChat.telegram_chat_id.not_in(selected),
        )
        if data.mode == "filtered":
            if data.scope == "selected":
                return {"chat_ids": [], "overflow": 0}
            stmt = catalog_filter(catalog_group_scope(stmt, data.scope, data.account_ids), data.q)
        ordered = stmt.order_by(TelegramChat.title, TelegramChat.telegram_chat_id)
        if data.mode == "approved":
            candidates = list(await db.scalars(ordered.join(
                MailingSourceApproval, MailingSourceApproval.chat_id == TelegramChat.telegram_chat_id,
            ).where(MailingSourceApproval.enabled.is_(True))))
            reasons = await source_reasons(db, candidates)
            approved = [chat_id for chat_id in candidates if reasons[chat_id] is None]
            return {"chat_ids": approved[:capacity], "overflow": max(0, len(approved) - capacity)}
        total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
        return {"chat_ids": list(await db.scalars(ordered.limit(capacity))), "overflow": max(0, total - capacity)}

    async def language_data(db, chat_id):
        row = await db.get(MailingGroupLanguage, chat_id)
        language = await db.scalar(select(group_language_expression()).where(MailingGroupLanguage.chat_id == chat_id))
        return {
            "language": language or "unknown", "manual": row.manual if row else None,
            "analyzed_at": stamp(row.analyzed_at) if row else None, "samples": row.samples if row else 0,
            "reading_allowed": bool(await db.scalar(select(allowed_source(chat_id)))),
        }

    async def require_language_source(db, chat_id, message="Налаштування мови доступне для погоджених груп"):
        chat = await db.get(TelegramChat, chat_id)
        if chat is None or chat.chat_type not in GROUPS:
            raise HTTPException(404, "Групу не знайдено")
        if (await source_reasons(db, [chat_id]))[chat_id] is not None:
            raise HTTPException(409, message)
        return chat

    async def topic_data(db, chat):
        topics = (await mailing_topics.load_topics(db, [chat.telegram_chat_id])).get(chat.telegram_chat_id, [])
        rules = await db.scalar(select(RecruitingSourcePolicy.rules).where(
            RecruitingSourcePolicy.telegram_chat_id == chat.telegram_chat_id))
        confirmed = await mailing_topics.confirmed_topic(db, chat.telegram_chat_id)
        suggested, _ = mailing_topics.suggest_topic(topics, rules) if chat.forum else (None, None)
        observed = await db.scalar(select(func.max(TelegramChatTopic.observed_at)).where(
            TelegramChatTopic.chat_id == chat.telegram_chat_id))
        return {
            "forum": chat.forum, "confirmed": confirmed, "suggested": suggested, "observed_at": stamp(observed),
            "reason": mailing_topics.forum_reason(chat.forum, topics, confirmed, rules),
            "topics": [{"id": item.id, "title": item.title, "closed": item.closed, "hidden": item.hidden,
                        "kind": mailing_topics.topic_kind(item.title)} for item in topics],
        }

    @router.get("/sources/{chat_id}/topic")
    async def read_group_topic(chat_id: int, db: DB):
        chat = await db.get(TelegramChat, chat_id)
        if chat is None or chat.chat_type not in GROUPS:
            raise HTTPException(404, "Групу не знайдено")
        return await topic_data(db, chat)

    @router.put("/sources/{chat_id}/topic")
    async def set_group_topic(chat_id: int, data: GroupTopicInput, db: DB):
        """Оператор підтверджує гілку для вакансій. Розділи не за темою, закриті й приховані гілки не приймаються."""
        await write_transaction(db)
        chat = await require_language_source(db, chat_id, "Вибір гілки доступний для погоджених груп")
        if data.topic_id is None:
            await db.execute(delete(MailingGroupTopic).where(MailingGroupTopic.chat_id == chat_id))
        else:
            if not chat.forum:
                raise HTTPException(409, "Група не є форумною")
            topic = await db.get(TelegramChatTopic, (chat_id, data.topic_id))
            if topic is None or topic.hidden:
                raise HTTPException(422, "Гілку не знайдено. Оновіть статус групи")
            if topic.closed:
                raise HTTPException(422, "Гілка закрита адміністраторами групи")
            if mailing_topics.topic_kind(topic.title) == "excluded":
                raise HTTPException(422, "Гілка не відповідає тематиці вакансій")
            statement = insert(MailingGroupTopic).values(chat_id=chat_id, topic_id=data.topic_id, confirmed_at=utc_now())
            await db.execute(statement.on_conflict_do_update(
                index_elements=[MailingGroupTopic.chat_id],
                set_={"topic_id": data.topic_id, "confirmed_at": utc_now()}))
        await db.commit()
        return await topic_data(db, chat)

    @router.get("/sources/{chat_id}/language")
    async def read_group_language(chat_id: int, db: DB):
        await require_language_source(db, chat_id)
        return await language_data(db, chat_id)

    @router.put("/sources/{chat_id}/language")
    async def set_group_language(chat_id: int, data: GroupLanguageInput, db: DB):
        await write_transaction(db)
        await require_language_source(db, chat_id)
        row = await db.get(MailingGroupLanguage, chat_id) or MailingGroupLanguage(chat_id=chat_id)
        row.manual = data.language
        db.add(row)
        await db.commit()
        return await language_data(db, chat_id)

    @router.post("/sources/{chat_id}/language/analyze")
    async def refresh_group_language(chat_id: int, db: DB):
        await write_transaction(db)
        await require_language_source(db, chat_id)
        if not await db.scalar(select(allowed_source(chat_id))):
            raise HTTPException(409, "Для аналізу потрібен дозвіл на читання повідомлень цієї групи в парсері")
        row = await db.get(MailingGroupLanguage, chat_id) or MailingGroupLanguage(chat_id=chat_id)
        row.detected, row.samples = await analyze_group(db, chat_id)
        row.analyzed_at = utc_now()
        db.add(row)
        await db.commit()
        return await language_data(db, chat_id)

    @router.post("/languages/materials")
    async def detect_material_languages(data: MaterialLanguageInput):
        return await asyncio.to_thread(lambda: [detect_language(text) for text in data.texts])

    @router.get("/sources/unpublished")
    async def unpublished_groups(
        db: DB, vacancy_id: Annotated[int, Query(gt=0, lt=2**63)],
        chat_ids: Annotated[list[Annotated[int, Field(ge=-(2**63), lt=0)]], Query(min_length=1, max_length=100)],
    ):
        vacancy = await db.get(Vacancy, vacancy_id)
        if vacancy is None or not is_current_vacancy(vacancy):
            raise HTTPException(409, "Потрібна чинна перевірена вакансія")
        published = select(PublicationPlan.id).where(
            PublicationPlan.chat_id == TelegramChat.telegram_chat_id, PublicationPlan.vacancy_id == vacancy_id,
            PublicationPlan.status == "published", PublicationPlan.dry_run.is_(False),
        ).exists()
        count = await db.scalar(
            select(func.count()).select_from(TelegramChat)
            .join(MailingSourceApproval, MailingSourceApproval.chat_id == TelegramChat.telegram_chat_id)
            .join(RecruitingSourcePolicy, RecruitingSourcePolicy.telegram_chat_id == TelegramChat.telegram_chat_id)
            .join(TelegramSourcePermission, TelegramSourcePermission.telegram_chat_id == TelegramChat.telegram_chat_id)
            .outerjoin(MailingExcludedGroup, MailingExcludedGroup.chat_id == TelegramChat.telegram_chat_id)
            .where(
                TelegramChat.telegram_chat_id.in_(chat_ids), TelegramChat.chat_type.in_(GROUPS),
                MailingSourceApproval.enabled.is_(True),
                MailingSourceApproval.policy_updated_at == RecruitingSourcePolicy.updated_at,
                TelegramSourcePermission.operation == "recruiting_publication",
                TelegramSourcePermission.allowed.is_(True), MailingExcludedGroup.chat_id.is_(None), ~published,
            )
        )
        return {"count": count}

    @router.post("/sources/import")
    async def import_sources(data: SourceImportRequest, db: DB):
        entries = [entry for line in data.entries for entry in line.split()]
        if not entries or len(entries) > 500:
            raise HTTPException(422, "Введіть від 1 до 500 джерел")
        return await import_source_references(db, entries)

    @router.get("/exclusions")
    async def exclusions(db: DB, q: Annotated[str, Query(max_length=120)] = "",
                         reason: ExclusionReason | None = None, limit: Limit = 50, offset: Offset = 0):
        rows = await db.execute(exclusion_query(q, reason).limit(limit).offset(offset))
        return [{"chat_id": row.chat_id, "title": chat.title, "username": chat.username,
                 "reason": row.reason, "created_at": stamp(row.created_at)} for row, chat in rows]

    @router.post("/exclusions")
    async def exclude(data: ExclusionInput, db: DB):
        entries = [entry for line in data.entries for entry in line.split()]
        if not entries or len(entries) > 500:
            raise HTTPException(422, "Введіть від 1 до 500 груп")
        await write_transaction(db)
        references = {entry: normalize_source_reference(entry) for entry in entries}
        ids = [int(ref) for ref in references.values() if ref and not ref.startswith("@")]
        names = [ref[1:] for ref in references.values() if ref and ref.startswith("@")]
        chats = list(await db.scalars(select(TelegramChat).where(
            TelegramChat.chat_type.in_(GROUPS),
            or_(TelegramChat.telegram_chat_id.in_(ids), func.lower(TelegramChat.username).in_(names)),
        )))
        known = {str(chat.telegram_chat_id) for chat in chats} | {
            "@" + chat.username.lower() for chat in chats if chat.username
        }
        await exclude_mailing_sources(db, [chat.telegram_chat_id for chat in chats], data.reason, utc_now())
        await db.commit()
        return {"matched": len(chats), "unresolved": [entry for entry, ref in references.items() if ref not in known]}

    @router.get("/exclusions/export")
    async def export_exclusions(db: DB, format: Literal["txt", "csv"],
                                q: Annotated[str, Query(max_length=120)] = "", reason: ExclusionReason | None = None):
        async def chunks():
            if format == "csv":
                yield "\ufeff" + csv_line(("Група", "Ім’я користувача", "ID", "Причина", "Додано"))
            rows = await db.stream(exclusion_query(q, reason).execution_options(yield_per=200))
            async for row, chat in rows:
                yield f"{row.chat_id}\n" if format == "txt" else csv_line((
                    chat.title, chat.username, row.chat_id, row.reason, stamp(row.created_at),
                ))
        return StreamingResponse(chunks(), media_type="text/plain" if format == "txt" else MEDIA_TYPES["csv"],
                                 headers={"Content-Disposition": f"attachment; filename=excluded-groups.{format}"})

    @router.delete("/exclusions", status_code=204)
    async def clear_exclusions(db: DB):
        await db.execute(delete(MailingExcludedGroup))
        await db.commit()
        return Response(status_code=204)

    @router.delete("/exclusions/{chat_id}", status_code=204)
    async def remove_exclusion(chat_id: int, db: DB):
        await db.delete(await required(db, MailingExcludedGroup, chat_id))
        await db.commit()
        return Response(status_code=204)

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
        if data.enabled and await db.get(MailingExcludedGroup, chat_id):
            raise HTTPException(409, "Група в чорному списку розсилок")
        policy = (await require_approved_publication_source(db, chat_id) if data.enabled
                  else await db.get(RecruitingSourcePolicy, chat_id))
        if data.enabled and (data.rules_reviewed_at is None or utc_naive(data.rules_reviewed_at) != policy.updated_at):
            raise HTTPException(409, "Підтвердьте актуальну редакцію правил групи")
        row = await db.get(MailingSourceApproval, chat_id) or MailingSourceApproval(chat_id=chat_id)
        row.revision = uuid4().hex
        row.policy_updated_at = policy.updated_at if policy else utc_now()
        row.enabled, row.allow_photo, row.allow_video = data.enabled, data.allow_photo, data.allow_video
        row.allow_document = data.allow_document
        row.allow_sticker = data.allow_sticker
        row.min_interval_minutes = data.min_interval_minutes
        row.hours = data.hours.model_dump(mode="json") if data.hours else None
        db.add(row)
        await db.commit()
        return approval_data(chat_id, row, policy, data.enabled)

    @router.get("/profiles")
    async def profiles(db: DB, limit: Limit = 50, offset: Offset = 0,
                       q: Annotated[str, Query(max_length=120)] = "",
                       state: Literal["enabled", "disabled", "running", "paused"] | None = None,
                       dialogue_mode: Literal["text", "ai"] | None = None):
        latest = select(MailingRun.status).where(MailingRun.profile_id == MailingProfile.id).order_by(
            MailingRun.id.desc(),
        ).limit(1).scalar_subquery()
        stmt = select(MailingProfile, latest).where(MailingProfile.archived_at.is_(None))
        if dialogue_mode:
            stmt = stmt.where(func.json_extract(MailingProfile.options, "$.dialogue.mode") == dialogue_mode)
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
        if data.draft_key:
            existing = await db.scalar(select(MailingProfile).where(
                MailingProfile.options["draft_key"].as_string() == data.draft_key,
            ))
            if existing is not None:
                if existing.archived_at is not None:
                    raise HTTPException(409, "Цю чернетку вже архівовано")
                return profile_data(existing)
        return await save_profile(db, MailingProfile(), data)

    @router.get("/profiles/{profile_id}")
    async def profile(profile_id: int, db: DB):
        return profile_data(await required(db, MailingProfile, profile_id))

    @router.put("/profiles/{profile_id}")
    async def edit_profile(profile_id: int, data: MailingOptions, db: DB,
                           revision: Annotated[str | None, Query(pattern=r"^[0-9a-f]{32}$")] = None):
        await write_transaction(db)
        row = await required(db, MailingProfile, profile_id)
        if revision is not None and revision != row.revision:
            raise HTTPException(409, "Кампанію змінено в іншій вкладці або під час іншої операції. Відкрийте актуальну версію перед збереженням.")
        data.draft_key = row.options.get("draft_key")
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
        materials = [{**item, "id": uuid4().hex} for item in original.options.get("library_materials", [])]
        selected = next((item["id"] for before, item in zip(original.options.get("library_materials", []), materials)
                         if before["id"] == original.options.get("selected_material_id")), None)
        imports = (await db.scalars(select(MailingImportReference)
                                   .where(MailingImportReference.profile_id == profile_id))).all()
        options = MailingOptions.model_validate({**original.options, "name": data.name,
                                                 "library_materials": materials, "selected_material_id": selected,
                                                 "draft_key": None,
                                                 "enabled": False, "dry_run": True})
        return await save_profile(db, MailingProfile(), options, copy_imports=imports)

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
    async def preview(profile_id: int, chat_id: int, db: DB, vacancy_id: Annotated[int | None, Query(gt=0)] = None):
        row = await required(db, MailingProfile, profile_id)
        if chat_id not in row.options["chat_ids"]:
            raise HTTPException(404, "Група поза профілем")
        result = await prepare_material(db, row, account_coordinator, [chat_id])
        if vacancy_id is None:
            return result
        source = next((item for item in result["sources"] if item["vacancy_id"] == vacancy_id), None)
        if source is None:
            raise HTTPException(404, "Матеріал поза профілем")
        return {**result, "sources": [source], "text": source["text"], "media": source["media"],
                "scheduled_at": source["scheduled_at"], "eligible": not source["errors"]}

    @router.post("/preview")
    async def preview_unsaved(data: MailingOptions, chat_id: int, db: DB, profile_id: int | None = None):
        if chat_id not in data.chat_ids:
            raise HTTPException(404, "Група поза профілем")
        await validate_references(db, data)
        existing = await required(db, MailingProfile, profile_id) if profile_id is not None else None
        draft = MailingProfile(id=profile_id, name=data.name, revision=existing.revision if existing else "preview",
                               options=data.model_dump(mode="json", exclude={"name"}))
        result = await prepare_material(db, draft, account_coordinator, [chat_id])
        result.pop("approval_token")
        for source in result["sources"]:
            source.pop("material_token")
        return result

    @router.post("/profiles/{profile_id}/simulate")
    async def simulate(profile_id: int, db: DB):
        row = await required(db, MailingProfile, profile_id)
        options = get_options(row)
        if options.auto_publication_language and options.chat_ids:
            await write_transaction(db)
            pending = list(await db.scalars(select(TelegramChat.telegram_chat_id).outerjoin(MailingGroupLanguage).where(
                TelegramChat.telegram_chat_id.in_(options.chat_ids), allowed_source(TelegramChat.telegram_chat_id),
                MailingGroupLanguage.manual.is_(None),
                or_(MailingGroupLanguage.analyzed_at.is_(None), MailingGroupLanguage.detected == "unknown"),
            )))
            reasons = await source_reasons(db, pending)
            for chat_id in pending:
                if reasons[chat_id] is None:
                    language = await db.get(MailingGroupLanguage, chat_id) or MailingGroupLanguage(chat_id=chat_id)
                    detected, samples = await analyze_group(db, chat_id)
                    # Нові дані парсера уточнюють невизначену мову; невдала спроба не стирає причину з історії.
                    if detected != "unknown" or language.analyzed_at is None:
                        language.detected, language.samples, language.method = detected, samples, "parser"
                        language.reason = None if detected != "unknown" else "language_few_messages"
                        language.analyzed_at = utc_now()
                        db.add(language)
            await db.commit()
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
            if material.get("missing_fields"):
                raise HTTPException(409, "Заповніть акаунти, групи, матеріали і час публікації перед запуском"
                                    if options.material_selection != "legacy" else
                                    "Заповніть акаунти, групи, вакансію, шаблон і час публікації перед запуском")
            failing = [source for source in material["sources"] if source["errors"] and not source.get("reserve")]
            raise HTTPException(409, {"sources": failing or material["sources"]})
        if not options.dry_run and (
            not data.confirm_publish or not data.confirm_recruiters or not data.approval_token
            or not compare_digest(data.approval_token, material["approval_token"])
            or not await db.scalar(select(automation_allowed()))
            or (options.extra_materials and set(data.approved_materials) != {
                source["material_token"] for source in material["sources"]
            })
        ):
            raise HTTPException(409, "Потрібні актуальний перегляд, підтвердження та ввімкнена автоматизація")
        run = await create_mailing_run(db, row, material, data.confirm_recruiters)
        return run_data(run, {"planned": len(material["sources"])})

    @router.get("/media")
    async def list_media(db: DB, limit: Limit = 50, offset: Offset = 0):
        return [media_data(row) for row in await db.scalars(select(MailingMedia).order_by(
            MailingMedia.uploaded_at.desc(), MailingMedia.id,
        ).limit(limit).offset(offset))]

    @router.post("/media", status_code=201)
    async def upload(request: Request, db: DB, library_photo: bool = False):
        return media_data(await upload_media(db, request, library_photo=library_photo))

    @router.get("/media/{media_id}/metadata")
    async def read_media_metadata(media_id: str, db: DB):
        return media_data(await required(db, MailingMedia, media_id))

    @router.get("/media/{media_id}")
    async def download(media_id: str, db: DB):
        row = await required(db, MailingMedia, media_id)
        if not await asyncio.to_thread(available_media, row):
            raise HTTPException(404, "Вкладення недоступне")
        filename = f"material-{row.id[:8]}.pdf" if row.kind == "document" else None
        return FileResponse(media_path(row), filename=filename,
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @router.delete("/media/{media_id}", status_code=204)
    async def delete_media(media_id: str, db: DB):
        await write_transaction(db)
        row = await required(db, MailingMedia, media_id)
        references = []
        for field in ("chat_templates", "extra_materials", "library_materials"):
            materials = func.json_each(MailingProfile.options, "$." + field).table_valued("value", joins_implicitly=True)
            references.append(select(materials.c.value).where(
                func.json_extract(materials.c.value, "$.media_id") == media_id,
            ).correlate(MailingProfile).exists())
        if await db.scalar(select(MailingProfile.id).where(
            MailingProfile.archived_at.is_(None),
            or_(MailingProfile.options["media_id"].as_string() == media_id, *references),
        ).limit(1)) or await db.scalar(select(MailingSlot.plan_id).where(
            MailingSlot.media_id == media_id,
        ).join(PublicationPlan).where(PublicationPlan.status.in_(("planned", "processing"))).limit(1)):
            raise HTTPException(409, "Вкладення використовується")
        if await db.scalar(select(MailingPublicationMaterial.plan_id).where(
            MailingPublicationMaterial.media_id == media_id,
        ).limit(1)):
            raise HTTPException(409, "Зображення збережено в історії матеріалів")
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
                   limit: Limit = 50, offset: Offset = 0, q: Annotated[str, Query(max_length=120)] = "",
                   state: Literal["running", "paused", "stopped", "completed"] | None = None,
                   started_from: AwareDatetime | None = None, started_until: AwareDatetime | None = None):
        await db.execute(text("BEGIN"))
        stmt = select(MailingRun)
        if profile_id is not None:
            stmt = stmt.where(MailingRun.profile_id == profile_id)
        if q.strip():
            stmt = stmt.where(func.gramgpt_casefold(MailingRun.snapshot["name"].as_string())
                              .contains(q.strip().casefold(), autoescape=True))
        if state:
            stmt = stmt.where(MailingRun.status == state)
        if started_from:
            stmt = stmt.where(MailingRun.created_at >= utc_naive(started_from))
        if started_until:
            stmt = stmt.where(MailingRun.created_at < utc_naive(started_until))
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

    @router.get("/runs/{run_id}/journal")
    async def journal(run_id: int, db: DB):
        await required(db, MailingRun, run_id)
        return await run_journal(db, run_id)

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
        check = None
        if action == "pause" and row.status == "running":
            row.status, row.paused_at = "paused", utc_now()
        elif action == "resume" and row.status == "paused":
            allowed = select(~emergency_latched()) if row.dry_run else select(automation_allowed())
            if not await db.scalar(allowed):
                raise HTTPException(409, "Діє глобальне блокування")
            check = await resume_run(db, row, utc_now())
            row.status, row.paused_at = "running", None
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
        result = run_data(row, (await run_counts(db, [run_id])).get(run_id, {}))
        return {**result, "resume_check": check} if check is not None else result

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

    @router.post("/runs/{run_id}/review/reconcile")
    async def reconcile(run_id: int, data: DeletionVerification, db: DB):
        """Автоматична звірка «Потребує звірки» з доступною історією груп (лише читання, з паузою між запитами).

        Публікація вважається надісланою лише тоді, коли в історії групи за час спроби знайдено рівно одне власне
        повідомлення акаунта з тим самим текстом. Інакше результат лишається невідомим для ручної звірки.
        Повторне надсилання не виконується.
        """
        if not data.confirm:
            raise HTTPException(422, "Підтвердьте звірку з історією груп")
        await required(db, MailingRun, run_id)
        now = utc_now()
        rows = (await db.execute(select(
            PublicationPlan.id, PublicationPlan.chat_id, PublicationPlan.started_at, PublicationPlan.finished_at,
            PublicationDraft.text, MailingSlot.text_format, TelegramAccount.phone,
        ).join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id)
         .join(PublicationDraft, PublicationDraft.id == PublicationPlan.draft_id)
         .join(TelegramAccount, TelegramAccount.id == PublicationPlan.account_id)
         .join(TelegramAccountChat, (TelegramAccountChat.account_id == TelegramAccount.id)
               & (TelegramAccountChat.telegram_chat_id == PublicationPlan.chat_id))
         .where(MailingSlot.run_id == run_id, PublicationPlan.status == "review", PublicationPlan.dry_run.is_(False),
                PublicationPlan.started_at.is_not(None), TelegramAccount.enabled.is_(True),
                TelegramAccount.status == "connected", TelegramAccountChat.active.is_(True),
                TelegramAccountChat.rights["can_read"].as_boolean().is_(True),
                ~account_restricted(TelegramAccount.id, now))
         .order_by(PublicationPlan.started_at, PublicationPlan.id))).all()
        everything = list(await db.scalars(select(PublicationPlan.id).join(MailingSlot).where(
            MailingSlot.run_id == run_id, PublicationPlan.status == "review", PublicationPlan.dry_run.is_(False))))
        total = len(everything)
        await db.rollback()
        # Акаунт не може прочитати групу (не підключений, обмежений, без права читання): лише ручна звірка.
        readable = {row[0] for row in rows}
        results = {plan_id: "unavailable" for plan_id in everything if plan_id not in readable}
        rows, limited = rows[:RECONCILE_LIMIT], set()
        for index, (plan_id, chat_id, started, finished, text, text_format, phone) in enumerate(rows):
            displayed, _ = format_mailing_text(text, text_format or "plain")
            if phone in limited or telegram_read_retry_after(phone):
                limited.add(phone)
                results[plan_id] = "unavailable"
                continue
            if not displayed.strip():
                results[plan_id] = "unavailable"  # публікація без тексту: збіг неможливо встановити достовірно
                continue
            if index:
                await asyncio.sleep(RECONCILE_PAUSE)
            try:
                async with asyncio.timeout(20):
                    found = await find_own_publications(phone, chat_id, displayed, started - timedelta(minutes=1),
                                                        (finished or started) + timedelta(minutes=10))
            except DialogSyncError as error:
                if error.category in ("rate_limit", "unauthorized"):
                    limited.add(phone)
                results[plan_id] = "unavailable"
                continue
            except Exception:  # noqa: BLE001 - будь-яка відмова читання лишає результат невідомим
                results[plan_id] = "unavailable"
                continue
            results[plan_id] = "found" if len(found) == 1 else "ambiguous" if found else "not_found"
            if len(found) == 1:
                results[plan_id] = ("found", found[0])
        await write_transaction(db)
        summary = {"found": 0, "not_found": 0, "ambiguous": 0, "unavailable": 0}
        checked = utc_now()
        for plan_id, outcome in results.items():
            state = outcome[0] if isinstance(outcome, tuple) else outcome
            if state == "found":
                updated = await db.scalar(update(PublicationPlan).where(
                    PublicationPlan.id == plan_id, PublicationPlan.status == "review",
                ).values(status="published", telegram_message_id=outcome[1], finished_at=checked)
                 .returning(PublicationPlan.id))
                if updated is None:
                    continue
                # Знайдену публікацію далі перевіряє наявний контроль наявності повідомлення.
                await db.execute(schedule_check(plan_id, checked))
            await db.execute(update(MailingSlot).where(MailingSlot.plan_id == plan_id).values(
                reconcile_result=state, reconciled_at=checked))
            summary[state] += 1
        await db.commit()
        return {**summary, "checked": len(results), "review_total": total or 0,
                "remaining": max(0, (total or 0) - summary["found"])}

    @router.post("/plans/{plan_id}/verify-deletion")
    async def verify_deletion(plan_id: int, data: DeletionVerification, db: DB):
        if not data.confirm:
            raise HTTPException(422, "Підтвердьте перевірку повідомлення в Telegram")
        scope = select(TelegramAccount.phone, PublicationPlan.chat_id, PublicationPlan.telegram_message_id).select_from(PublicationPlan).join(
            MailingSlot, MailingSlot.plan_id == PublicationPlan.id,
        ).join(TelegramAccount, TelegramAccount.id == PublicationPlan.account_id).join(
            TelegramAccountChat, (TelegramAccountChat.account_id == TelegramAccount.id)
            & (TelegramAccountChat.telegram_chat_id == PublicationPlan.chat_id),
        ).where(
            PublicationPlan.id == plan_id, PublicationPlan.status == "published", PublicationPlan.dry_run.is_(False),
            PublicationPlan.telegram_message_id.is_not(None), TelegramAccount.enabled.is_(True),
            TelegramAccount.status == "connected",
            TelegramAccountChat.active.is_(True), TelegramAccountChat.rights["can_read"].as_boolean().is_(True),
            # Обмежений Telegram акаунт не виконує навіть перевірки: обмеження діє для всіх операцій.
            ~account_restricted(TelegramAccount.id, utc_now()),
        )
        observed = (await db.execute(scope)).one_or_none()
        if observed is None:
            raise HTTPException(409, "Перевіряти можна лише відому публікацію доступного акаунта")
        phone, chat_id, message_id = observed
        await db.rollback()
        try:
            async with asyncio.timeout(15):
                missing = await recruiting_publication_is_missing(phone, chat_id, message_id)
        except DialogSyncError as error:
            if error.category == "rate_limit":
                raise HTTPException(429, "Telegram тимчасово обмежив перевірку",
                                    headers={"Retry-After": str(error.retry_after)}) from None
            raise HTTPException(409, "Не вдалося підтвердити доступ до публікації") from None
        except TimeoutError:
            raise HTTPException(504, "Час очікування Telegram вичерпано") from None
        except Exception:
            raise HTTPException(502, "Перевірку публікації не завершено") from None
        verified_at = utc_now() if missing else None
        updated = await db.scalar(update(MailingSlot).where(
            MailingSlot.plan_id == plan_id, scope.where(
                TelegramAccount.phone == phone, PublicationPlan.telegram_message_id == message_id,
            ).correlate(None).exists(),
        ).values(deleted_confirmed_at=verified_at, check_state="deleted" if missing else "present",
                 check_after=None, checked_at=utc_now()).returning(MailingSlot.plan_id))
        if updated is None:
            raise HTTPException(409, "Доступ до публікації змінився під час перевірки")
        if missing:
            await set_category(db, chat_id, "manual_review", "message_deleted")
        await db.commit()
        return {"plan_id": plan_id, "deleted_confirmed_at": stamp(verified_at)}

    @router.get("/statistics")
    async def statistics(filters: Annotated[StatisticsFilters, Query()], db: DB):
        field = {"profile": MailingRun.profile_id, "account": PublicationPlan.account_id,
                 "source": PublicationPlan.chat_id}[filters.group]
        conditions = filters.conditions()
        ids = (select(field.label("identity")).select_from(PublicationPlan).join(MailingSlot).join(MailingRun).join(MailingProfile)
               .where(*conditions)
               .group_by(field).order_by(field).limit(filters.limit).offset(filters.offset).subquery())
        rows = await db.execute(select(field, PublicationPlan.status, func.count(), func.count(MailingSlot.deleted_confirmed_at)).select_from(PublicationPlan)
                                .join(MailingSlot).join(MailingRun).join(MailingProfile)
                                .join(ids, field.is_not_distinct_from(ids.c.identity))
                                .where(*conditions)
                                .group_by(field, PublicationPlan.status).order_by(field, PublicationPlan.status))
        result = {}
        for identity, status, count, deleted in rows:
            values = result.setdefault(identity, {})
            values[status] = count
            if deleted:
                values["confirmed_deleted"] = values.get("confirmed_deleted", 0) + deleted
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

    add_preparation_routes(router, DB, required=required, save_profile=save_profile, profile_data=profile_data)
    add_approval_routes(router, DB)
    add_account_group_routes(router, DB)
    add_account_state_routes(router, DB)
    add_dashboard_routes(router, DB)
    mailing_topics.add_topic_routes(router, DB)
    add_language_routes(router, DB, required=required)
    return add_stats_routes(router, DB)

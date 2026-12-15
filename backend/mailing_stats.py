"""Статистика, категорії груп і експорт для модуля «Чат-розсилки»."""

from datetime import timedelta, timezone
import json
from typing import Annotated, Literal

from fastapi import HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import String, and_, case, cast, delete, func, or_, select, update
from starlette.responses import StreamingResponse

from account_antispam import RESTRICTION_ANTISPAM, account_statuses, record_antispam
from mailing_groups import ACCOUNT_BLOCKS, CATEGORIES, GROUP_FORBIDDEN, MANUAL_RECOVERY, set_category
from mailing_languages import GroupLanguage, PublicationLanguage, group_language_expression, material_language
from mailing_models import (
    MailingAssignment, MailingExcludedGroup, MailingGroupCategory, MailingGroupLanguage, MailingProfile,
    MailingPublicationLanguage, MailingPublicationMaterial, MailingRun, MailingSlot, MailingSourceApproval,
)
from mailing_preparation import source_reasons
from mailing_rules import exclude_mailing_sources
from models import (
    CoordinatorRestriction, CoordinatorTask, PublicationPlan, TelegramAccount, TelegramAccountAvailability, TelegramChat,
)
from parser_api import stamp
from parser_exports import MEDIA_TYPES, csv_line, stream_xlsx
from parser_service import write_transaction
from vacancy_api import utc_now

GROUPS = ("group", "supergroup")
STATES = ("published", "sent", "unverifiable", "moderation", "absent", "deleted", "forbidden", "failed", "review",
          "planned", "processing", "expired", "not_sent", "cancelled", "simulated", "reserve")
SUCCESS = ("published", "sent", "unverifiable")
ATTEMPTED = (*SUCCESS, "moderation", "absent", "deleted", "forbidden", "failed", "review")
PUBLICATION_FIELDS = ("plan_id", "run_id", "campaign", "chat_id", "title", "username", "link", "account_id",
                      "account", "published_at", "scheduled_at", "state", "reason", "telegram_message_id", "category",
                      "material_id", "material_format", "media_id", "message_link", "views", "reactions", "replies",
                      "clicks", "leads", "group_language", "material_language")
GROUP_FIELDS = ("chat_id", "title", "username", "link", "category", "reason", "manual", "last_state",
                "last_published_at", "account", "telegram_message_id", "published", "failed", "group_language")
ChatID = Annotated[int, Field(ge=-(2**63), lt=0)]
Identity = Annotated[int, Field(gt=0, le=2**63 - 1)]


def link(username):
    return f"https://t.me/{username}" if username else None


def publication_state(now):
    published = PublicationPlan.status == "published"
    return case(
        # «Видалено» лише після підтвердження оператора; автоматична відсутність — «Не знайдено».
        (and_(published, MailingSlot.deleted_confirmed_at.is_not(None)), "deleted"),
        (and_(published, MailingSlot.check_state == "missing"), "moderation"),
        (and_(published, MailingSlot.check_state == "absent"), "absent"),
        (and_(published, MailingSlot.check_state == "present"), "published"),
        (and_(published, MailingSlot.check_state == "unverifiable"), "unverifiable"),
        (published, "sent"),
        (and_(PublicationPlan.status == "failed", MailingSlot.failure_reason.in_(GROUP_FORBIDDEN)), "forbidden"),
        (and_(PublicationPlan.status == "planned", MailingSlot.expires_at < now), "expired"),
        # Спроби надсилання не було (час минув або умови змінилися): це не невдала спроба публікації.
        (and_(PublicationPlan.status == "failed", PublicationPlan.started_at.is_(None)), "not_sent"),
        else_=PublicationPlan.status,
    )


def group_category():
    return case(
        (MailingExcludedGroup.chat_id.is_not(None), "blacklist"),
        else_=func.coalesce(MailingGroupCategory.category, "unchecked"),
    )


def group_reason():
    return case((MailingExcludedGroup.chat_id.is_not(None), MailingExcludedGroup.reason),
                else_=MailingGroupCategory.reason)


def failure_reason():
    last_error = select(CoordinatorTask.last_error).where(
        CoordinatorTask.publication_id == PublicationPlan.id,
    ).order_by(CoordinatorTask.id.desc()).limit(1).correlate(PublicationPlan).scalar_subquery()
    return func.coalesce(MailingSlot.failure_reason, case(
        (PublicationPlan.status.in_(("failed", "review")), last_error), else_=None,
    ))


class StatsFilters(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    q: str | None = Field(None, max_length=120)
    state: Literal[STATES] | None = None
    category: Literal[CATEGORIES] | None = None
    account_id: Identity | None = None
    profile_id: Identity | None = None
    run_id: Identity | None = None
    chat_id: ChatID | None = None
    material_id: str | None = Field(None, pattern=r"^[0-9a-f]{32}$")
    material_format: Literal["text", "photo", "captioned_photo"] | None = None
    group_language: GroupLanguage | None = None
    material_language: PublicationLanguage | None = None
    date_from: AwareDatetime | None = None
    date_until: AwareDatetime | None = None
    sort: Literal["date", "title", "account", "state", "category", "campaign"] = "date"
    order: Literal["asc", "desc"] = "desc"

    def scope(self, *, with_state=True):
        conditions = []
        for column, value in ((func.coalesce(PublicationPlan.account_id, MailingAssignment.account_id), self.account_id),
                              (MailingRun.profile_id, self.profile_id),
                              (MailingSlot.run_id, self.run_id), (PublicationPlan.chat_id, self.chat_id),
                              (MailingPublicationMaterial.material_id, self.material_id),
                              (MailingPublicationMaterial.format, self.material_format),
                              (func.coalesce(MailingPublicationLanguage.group_language, "unknown"), self.group_language),
                              (func.coalesce(MailingPublicationLanguage.material_language, "unknown"), self.material_language)):
            if value is not None:
                conditions.append(column == value)
        moment = func.coalesce(PublicationPlan.started_at, PublicationPlan.scheduled_at)
        if self.date_from:
            conditions.append(moment >= utc(self.date_from))
        if self.date_until:
            conditions.append(moment < utc(self.date_until))
        if self.q and (needle := self.q.casefold().removeprefix("@")):
            conditions.append(or_(
                func.gramgpt_casefold(TelegramChat.title).contains(needle, autoescape=True),
                func.gramgpt_casefold(TelegramChat.username).contains(needle, autoescape=True),
                cast(PublicationPlan.chat_id, String).contains(needle, autoescape=True),
                func.gramgpt_casefold(TelegramAccount.name).contains(needle, autoescape=True),
                func.gramgpt_casefold(MailingProfile.name).contains(needle, autoescape=True),
            ))
        if self.category:
            conditions.append(group_category() == self.category)
        if with_state and self.state:
            conditions.append(publication_state(utc_now()) == self.state)
        return conditions


class PagedStats(StatsFilters):
    limit: int = Field(50, ge=1, le=200)
    offset: int = Field(0, ge=0, le=2**31 - 1)


class GroupFilters(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    q: str | None = Field(None, max_length=120)
    category: Literal[CATEGORIES] | None = None
    sort: Literal["title", "category", "date"] = "title"
    order: Literal["asc", "desc"] = "asc"
    limit: int = Field(50, ge=1, le=500)
    offset: int = Field(0, ge=0, le=2**31 - 1)


class ExportFilters(StatsFilters):
    kind: Literal["successful", "rejected", "unchecked", "blacklist", "verified", "all", "selected"]
    format: Literal["txt", "csv", "xlsx"]
    chat_ids: list[ChatID] = Field(default_factory=list, max_length=5000)


class RecoveryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: bool = False


class CategoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    category: Literal[CATEGORIES]
    reason: str | None = Field(None, max_length=120)


def utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def publication_query(now):
    state = publication_state(now).label("state")
    account_id = func.coalesce(PublicationPlan.account_id, MailingAssignment.account_id)
    return (
        select(
            PublicationPlan.id.label("plan_id"), MailingSlot.run_id, MailingProfile.name.label("campaign"),
            PublicationPlan.chat_id, TelegramChat.title, TelegramChat.username, account_id.label("account_id"),
            TelegramAccount.name.label("account"), PublicationPlan.started_at, PublicationPlan.finished_at,
            PublicationPlan.scheduled_at, PublicationPlan.status, state, failure_reason().label("reason"),
            PublicationPlan.telegram_message_id, group_category().label("category"),
            MailingSlot.check_state, MailingSlot.checked_at, PublicationPlan.dry_run,
            MailingPublicationMaterial.material_id, MailingPublicationMaterial.format.label("material_format"),
            MailingPublicationMaterial.media_id, MailingPublicationMaterial.views, MailingPublicationMaterial.reactions,
            MailingPublicationMaterial.replies,
            func.coalesce(MailingPublicationLanguage.group_language, "unknown").label("group_language"),
            func.coalesce(MailingPublicationLanguage.material_language, "unknown").label("material_language"),
        )
        .select_from(PublicationPlan)
        .join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id)
        .join(MailingRun, MailingRun.id == MailingSlot.run_id)
        .join(MailingProfile, MailingProfile.id == MailingRun.profile_id)
        .outerjoin(MailingPublicationMaterial, MailingPublicationMaterial.plan_id == PublicationPlan.id)
        .outerjoin(MailingPublicationLanguage, MailingPublicationLanguage.plan_id == PublicationPlan.id)
        .outerjoin(MailingAssignment, and_(
            MailingAssignment.run_id == MailingSlot.run_id, MailingAssignment.chat_id == PublicationPlan.chat_id,
        ))
        .outerjoin(TelegramChat, TelegramChat.telegram_chat_id == PublicationPlan.chat_id)
        .outerjoin(TelegramAccount, TelegramAccount.id == account_id)
        .outerjoin(MailingGroupCategory, MailingGroupCategory.chat_id == PublicationPlan.chat_id)
        .outerjoin(MailingExcludedGroup, MailingExcludedGroup.chat_id == PublicationPlan.chat_id)
    )


def publication_row(row):
    published = row.finished_at if row.status == "published" else None
    message_link = None
    if row.telegram_message_id:
        if row.username:
            message_link = f"https://t.me/{row.username}/{row.telegram_message_id}"
        elif row.chat_id < -1000000000000:
            message_link = f"https://t.me/c/{-row.chat_id - 1000000000000}/{row.telegram_message_id}"
    return {
        "plan_id": row.plan_id, "run_id": row.run_id, "campaign": row.campaign, "chat_id": row.chat_id,
        "title": row.title, "username": row.username, "link": link(row.username), "account_id": row.account_id,
        "account": row.account, "published_at": stamp(published), "scheduled_at": stamp(row.scheduled_at),
        "started_at": stamp(row.started_at), "state": row.state, "reason": row.reason,
        "telegram_message_id": row.telegram_message_id, "category": row.category,
        "checked_at": stamp(row.checked_at), "dry_run": row.dry_run,
        "material_id": row.material_id, "material_format": row.material_format, "media_id": row.media_id,
        "message_link": message_link, "views": row.views, "reactions": row.reactions, "replies": row.replies,
        "clicks": None, "leads": None,
        "group_language": row.group_language, "material_language": row.material_language,
    }


def reserve_query(filters):
    statement = (select(MailingAssignment.run_id, MailingAssignment.chat_id, MailingAssignment.reserve_reason,
                        MailingAssignment.created_at, TelegramChat.title, TelegramChat.username,
                        MailingProfile.name.label("campaign"), group_category().label("category"),
                        group_language_expression().label("group_language"))
                 .join(MailingRun, MailingRun.id == MailingAssignment.run_id)
                 .join(MailingProfile, MailingProfile.id == MailingRun.profile_id)
                 .outerjoin(TelegramChat, TelegramChat.telegram_chat_id == MailingAssignment.chat_id)
                 .outerjoin(MailingGroupCategory, MailingGroupCategory.chat_id == MailingAssignment.chat_id)
                 .outerjoin(MailingExcludedGroup, MailingExcludedGroup.chat_id == MailingAssignment.chat_id)
                 .outerjoin(MailingGroupLanguage, MailingGroupLanguage.chat_id == MailingAssignment.chat_id)
                 .where(MailingAssignment.account_id.is_(None)))
    if filters.account_id or filters.material_id or filters.material_format or filters.material_language:
        return statement.where(False)
    for column, value in ((MailingAssignment.run_id, filters.run_id), (MailingRun.profile_id, filters.profile_id),
                          (MailingAssignment.chat_id, filters.chat_id), (group_category(), filters.category),
                          (group_language_expression(), filters.group_language)):
        if value is not None:
            statement = statement.where(column == value)
    if filters.date_from:
        statement = statement.where(MailingAssignment.created_at >= utc(filters.date_from))
    if filters.date_until:
        statement = statement.where(MailingAssignment.created_at < utc(filters.date_until))
    if filters.q and (needle := filters.q.casefold().removeprefix("@")):
        statement = statement.where(or_(
            func.gramgpt_casefold(TelegramChat.title).contains(needle, autoescape=True),
            func.gramgpt_casefold(TelegramChat.username).contains(needle, autoescape=True),
            cast(MailingAssignment.chat_id, String).contains(needle, autoescape=True),
            func.gramgpt_casefold(MailingProfile.name).contains(needle, autoescape=True),
        ))
    return statement


def reserve_row(row):
    return {
        **dict.fromkeys(PUBLICATION_FIELDS),
        "run_id": row.run_id, "campaign": row.campaign, "chat_id": row.chat_id,
        "title": row.title, "username": row.username, "link": link(row.username),
        "state": "reserve", "reason": row.reserve_reason, "category": row.category,
        "group_language": row.group_language,
    }


def sort_columns(filters, now):
    columns = {
        "date": func.coalesce(PublicationPlan.started_at, PublicationPlan.scheduled_at),
        "title": func.gramgpt_casefold(TelegramChat.title), "account": func.gramgpt_casefold(TelegramAccount.name),
        "state": publication_state(now), "category": group_category(),
        "campaign": func.gramgpt_casefold(MailingProfile.name),
    }
    column = columns[filters.sort]
    return [column.desc() if filters.order == "desc" else column.asc(),
            PublicationPlan.id.desc() if filters.order == "desc" else PublicationPlan.id.asc()]


def group_query():
    last = (select(PublicationPlan.id).join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id)
            .where(PublicationPlan.chat_id == TelegramChat.telegram_chat_id, PublicationPlan.dry_run.is_(False),
                   PublicationPlan.status.in_(("published", "failed", "review")))
            .order_by(PublicationPlan.finished_at.desc(), PublicationPlan.id.desc()).limit(1)
            .correlate(TelegramChat).scalar_subquery())

    def tally(statuses):
        return (select(func.count()).select_from(PublicationPlan).join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id)
                .where(PublicationPlan.chat_id == TelegramChat.telegram_chat_id, PublicationPlan.dry_run.is_(False),
                       PublicationPlan.status.in_(statuses)).correlate(TelegramChat).scalar_subquery())
    return (
        select(TelegramChat.telegram_chat_id.label("chat_id"), TelegramChat.title, TelegramChat.username,
               group_category().label("category"), group_reason().label("reason"),
               group_language_expression().label("group_language"),
               func.coalesce(MailingGroupCategory.manual, False).label("manual"),
               func.coalesce(MailingGroupCategory.updated_at, MailingExcludedGroup.created_at).label("updated_at"),
               last.label("last_plan_id"), tally(("published",)).label("published"),
               tally(("failed", "review")).label("failed"))
        .select_from(TelegramChat)
        .outerjoin(MailingGroupCategory, MailingGroupCategory.chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(MailingExcludedGroup, MailingExcludedGroup.chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(MailingGroupLanguage, MailingGroupLanguage.chat_id == TelegramChat.telegram_chat_id)
        .where(TelegramChat.chat_type.in_(GROUPS))
    )


def group_conditions(filters):
    conditions = []
    if filters.category:
        conditions.append(group_category() == filters.category)
    if filters.q and (needle := filters.q.casefold().removeprefix("@")):
        conditions.append(or_(
            func.gramgpt_casefold(TelegramChat.title).contains(needle, autoescape=True),
            func.gramgpt_casefold(TelegramChat.username).contains(needle, autoescape=True),
            cast(TelegramChat.telegram_chat_id, String).contains(needle, autoescape=True),
        ))
    return conditions


async def group_rows(db, statement, now):
    rows = (await db.execute(statement)).all()
    plan_ids = [row.last_plan_id for row in rows if row.last_plan_id]
    last = {}
    if plan_ids:
        details = await db.execute(publication_query(now).where(PublicationPlan.id.in_(plan_ids)))
        last = {item.plan_id: item for item in details}
    result = []
    for row in rows:
        plan = last.get(row.last_plan_id)
        result.append({
            "chat_id": row.chat_id, "title": row.title, "username": row.username, "link": link(row.username),
            "category": row.category, "reason": row.reason, "manual": bool(row.manual),
            "group_language": row.group_language,
            "updated_at": stamp(row.updated_at), "published": row.published, "failed": row.failed,
            "last_state": plan.state if plan else None,
            "last_published_at": stamp(plan.finished_at) if plan and plan.status == "published" else None,
            "account": plan.account if plan else None,
            "telegram_message_id": plan.telegram_message_id if plan else None,
        })
    return result


async def account_states(db, now):
    restrictions = {row.subject_id: row for row in await db.execute(
        select(CoordinatorRestriction.subject_id, CoordinatorRestriction.reason, CoordinatorRestriction.retry_at)
        .where(CoordinatorRestriction.scope == "account", CoordinatorRestriction.recovered_at.is_(None),
               or_(CoordinatorRestriction.retry_at > now, CoordinatorRestriction.reason.in_(tuple(ACCOUNT_BLOCKS)))))}
    # Окремі обмеження Telegram на вступ до груп (FloodWait на вступ, забагато груп).
    joins = {row.subject_id: row for row in await db.execute(
        select(CoordinatorRestriction.subject_id, CoordinatorRestriction.reason, CoordinatorRestriction.retry_at)
        .where(CoordinatorRestriction.scope == "mailing_join", CoordinatorRestriction.retry_at > now))}
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today = dict((await db.execute(
        select(PublicationPlan.account_id, func.count()).join(MailingSlot, MailingSlot.plan_id == PublicationPlan.id)
        .where(PublicationPlan.dry_run.is_(False), PublicationPlan.status.in_(("processing", "published", "review")),
                PublicationPlan.started_at >= start, PublicationPlan.started_at < start + timedelta(days=1))
        .group_by(PublicationPlan.account_id))).all())
    assigned = dict((await db.execute(
        select(MailingAssignment.account_id, func.count()).join(MailingRun, MailingRun.id == MailingAssignment.run_id)
        .where(MailingRun.status.in_(("running", "paused")), MailingAssignment.account_id.is_not(None))
        .group_by(MailingAssignment.account_id))).all())
    rows = await db.execute(select(TelegramAccount.id, TelegramAccount.name, TelegramAccount.status,
                                   TelegramAccount.enabled, TelegramAccountAvailability.state)
                            .outerjoin(TelegramAccountAvailability)
                            .order_by(TelegramAccount.id))
    unified = await account_statuses(db, now=now)
    result = []
    for identity, name, status, enabled, availability in rows:
        restriction = restrictions.get(identity)
        antispam = unified.get(identity, {})
        if not enabled:
            state, reason = "disabled", "disabled"
        elif status != "connected":
            state, reason = "restricted", status or "disconnected"
        elif availability not in (None, "available"):
            state, reason = "restricted", availability
        elif restriction:
            state, reason = "restricted", restriction.reason
        elif antispam.get("publication_blocked"):
            # SpamBlock або блокування з @SpamBot чи від оператора — той самий стан, що й у розділі «Акаунти».
            blocked = antispam["antispam"]
            state, reason = "restricted", ("spam_block" if blocked["state"] == "spam_block"
                                           else "account_frozen" if blocked["reason"] == "account_frozen" else "blocked")
        else:
            state, reason = "active", None
        result.append({"account_id": identity, "name": name, "state": state, "reason": reason,
                       "account_status": antispam or None,
                       "until": stamp(restriction.retry_at) if restriction else None,
                       "needs_confirmation": bool(restriction and restriction.reason in MANUAL_RECOVERY),
                       "published_today": today.get(identity, 0), "assigned_groups": assigned.get(identity, 0),
                       "join_reason": joins[identity].reason if identity in joins else None,
                       "join_until": stamp(joins[identity].retry_at) if identity in joins else None})
    return result


def add_stats_routes(router, DB):
    @router.get("/stats/summary")
    async def stats_summary(filters: Annotated[StatsFilters, Query()], db: DB):
        now = utc_now()
        base = publication_query(now).where(*filters.scope(with_state=False)).subquery()
        counts = dict((await db.execute(select(base.c.state, func.count()).group_by(base.c.state))).all())
        reserve = reserve_query(filters).subquery()
        chats = select(base.c.chat_id).union(select(reserve.c.chat_id))
        groups = await db.scalar(select(func.count()).select_from(chats.subquery()))
        unchecked_scope = await db.scalar(select(func.count(func.distinct(base.c.chat_id)))
                                          .where(base.c.category == "unchecked"))
        counts["reserve"] = await db.scalar(select(func.count()).select_from(reserve)) or 0
        category_rows = await db.execute(select(group_category(), func.count()).select_from(TelegramChat)
                                         .outerjoin(MailingGroupCategory, MailingGroupCategory.chat_id == TelegramChat.telegram_chat_id)
                                         .outerjoin(MailingExcludedGroup, MailingExcludedGroup.chat_id == TelegramChat.telegram_chat_id)
                                         .where(TelegramChat.chat_type.in_(GROUPS)).group_by(group_category()))
        categories = {name: 0 for name in CATEGORIES} | dict(category_rows.all())
        successful = sum(counts.get(key, 0) for key in SUCCESS)
        attempted = sum(counts.get(key, 0) for key in ATTEMPTED)
        accounts = await account_states(db, now)
        return {
            "groups": groups or 0, "states": {key: counts.get(key, 0) for key in STATES},
            "successful": successful, "attempted": attempted,
            "failed": sum(counts.get(state, 0) for state in ("failed", "expired", "forbidden")),
            "success_rate": round(successful * 100 / attempted, 1) if attempted else None,
            "unchecked_groups": unchecked_scope or 0, "categories": categories,
            "accounts": {"active": sum(item["state"] == "active" for item in accounts),
                         "restricted": sum(item["state"] == "restricted" for item in accounts)},
            "updated_at": stamp(now),
        }

    @router.get("/stats/publications")
    async def stats_publications(filters: Annotated[PagedStats, Query()], db: DB):
        now = utc_now()
        if filters.state == "reserve":
            statement = reserve_query(filters)
            total = await db.scalar(select(func.count()).select_from(statement.subquery()))
            sort = {"date": MailingAssignment.created_at, "title": TelegramChat.title,
                    "campaign": MailingProfile.name, "category": group_category()}.get(filters.sort)
            order = [] if sort is None else [sort.asc() if filters.order == "asc" else sort.desc()]
            rows = await db.execute(statement.order_by(*order, MailingAssignment.run_id.desc(), MailingAssignment.chat_id)
                                    .limit(filters.limit).offset(filters.offset))
            return {"total": total, "rows": [reserve_row(row) for row in rows]}
        statement = publication_query(now).where(*filters.scope())
        total = await db.scalar(select(func.count()).select_from(statement.subquery()))
        rows = await db.execute(statement.order_by(*sort_columns(filters, now)).limit(filters.limit).offset(filters.offset))
        return {"total": total, "rows": [publication_row(row) for row in rows]}

    @router.get("/stats/languages")
    async def stats_languages(filters: Annotated[StatsFilters, Query()], db: DB):
        catalog = (await db.execute(select(
            MailingSourceApproval.chat_id, group_language_expression(),
        ).outerjoin(MailingGroupLanguage, MailingGroupLanguage.chat_id == MailingSourceApproval.chat_id)
          .where(MailingSourceApproval.enabled.is_(True)))).all()
        reasons = await source_reasons(db, [chat_id for chat_id, _ in catalog])
        catalog_counts = {}
        for chat_id, language in catalog:
            if reasons[chat_id] is None:
                catalog_counts[language] = catalog_counts.get(language, 0) + 1
        base = publication_query(utc_now()).where(*filters.scope(), PublicationPlan.dry_run.is_(False)).subquery()
        rows = (await db.execute(select(
            base.c.group_language, base.c.material_language,
            func.count(func.distinct(base.c.chat_id)).label("groups"),
            func.count().filter(base.c.status == "published").label("successful"),
            func.count().filter(base.c.status == "failed").label("failed"),
            func.sum(base.c.views).label("views"), func.sum(base.c.reactions).label("reactions"),
            func.sum(base.c.replies).label("replies"),
        ).group_by(base.c.group_language, base.c.material_language)
         .order_by(base.c.group_language, base.c.material_language))).mappings()
        return {"catalog_groups": catalog_counts, "publications": [{**row, "leads": None} for row in rows]}

    @router.get("/stats/materials")
    async def stats_materials(
        db: DB,
        sort: Literal["planned", "successful", "failed", "deleted", "views", "reactions", "replies"] = "successful",
        profile_id: Identity | None = None,
        group_language: GroupLanguage | None = None,
        publication_language: PublicationLanguage | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 25,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        base = publication_query(utc_now()).where(MailingPublicationMaterial.material_id.is_not(None))
        if profile_id is not None:
            base = base.where(MailingRun.profile_id == profile_id)
        if group_language is not None:
            base = base.where(func.coalesce(MailingPublicationLanguage.group_language, "unknown") == group_language)
        if publication_language is not None:
            base = base.where(func.coalesce(MailingPublicationLanguage.material_language, "unknown") == publication_language)
        base = base.subquery()
        totals = select(
            base.c.material_id, func.max(base.c.plan_id).label("latest"),
            func.count().label("planned"),
            func.count().filter(base.c.status == "published").label("successful"),
            func.count().filter(base.c.status == "failed").label("failed"),
            func.count().filter(base.c.state == "deleted").label("deleted"),
            func.json_group_array(func.distinct(base.c.material_language)).label("published_languages"),
            func.sum(base.c.views).label("views"), func.sum(base.c.reactions).label("reactions"),
            func.sum(base.c.replies).label("replies"),
            func.json_group_array(func.distinct(base.c.chat_id)).filter(base.c.status == "published").label("groups"),
            func.json_group_array(func.distinct(base.c.account_id)).filter(
                base.c.status == "published", base.c.account_id.is_not(None),
            ).label("accounts"),
        ).group_by(base.c.material_id).subquery()
        material = func.json_each(MailingProfile.options, "$.library_materials").table_valued("value", joins_implicitly=True)
        material_id = func.json_extract(material.c.value, "$.id")
        body = func.json_extract(material.c.value, "$.text")
        media_id = func.json_extract(material.c.value, "$.media_id")
        catalog = select(
            material_id.label("material_id"), func.json_extract(material.c.value, "$.name").label("name"),
            body.label("body"), media_id.label("media_id"),
            case((media_id.is_(None), "text"), (func.trim(body) == "", "photo"),
                 else_="captioned_photo").label("format"),
            func.coalesce(func.json_extract(material.c.value, "$.language"), "auto").label("configured_language"),
        ).select_from(MailingProfile, material).where(MailingProfile.archived_at.is_(None))
        if profile_id is not None:
            catalog = catalog.where(MailingProfile.id == profile_id)
        catalog = catalog.subquery()
        history = select(
            totals.c.material_id, MailingPublicationMaterial.name, MailingPublicationMaterial.body,
            MailingPublicationMaterial.media_id, MailingPublicationMaterial.format, cast("auto", String),
        ).join(MailingPublicationMaterial, MailingPublicationMaterial.plan_id == totals.c.latest).where(
            ~select(catalog.c.material_id).where(catalog.c.material_id == totals.c.material_id).exists(),
        )
        entries = select(catalog).union_all(history).subquery()
        query = select(
            entries, *(func.coalesce(totals.c[key], 0).label(key) for key in ("planned", "successful", "failed", "deleted")),
            totals.c.views, totals.c.reactions, totals.c.replies, totals.c.groups, totals.c.accounts,
            totals.c.published_languages,
        ).outerjoin(totals, totals.c.material_id == entries.c.material_id)
        if group_language is not None or publication_language is not None:
            query = query.where(totals.c.material_id.is_not(None))
        rows = (await db.execute(query.order_by(query.selected_columns[sort].desc().nulls_last(),
                                               query.selected_columns.successful.desc(),
                                               entries.c.material_id)
                                 .limit(limit).offset(offset))).mappings()
        return [
            {**row, "groups": json.loads(row["groups"] or "[]"), "accounts": json.loads(row["accounts"] or "[]"),
             "material_language": material_language(row["configured_language"], row["body"], row["media_id"]),
             "published_languages": json.loads(row["published_languages"] or "[]"),
             "clicks": None, "leads": None}
            for row in rows
        ]

    @router.get("/stats/accounts")
    async def stats_accounts(db: DB):
        return await account_states(db, utc_now())

    @router.post("/stats/accounts/{account_id}/confirm-recovery")
    async def confirm_recovery(account_id: int, data: RecoveryInput, db: DB):
        """Оператор підтверджує, що Telegram зняв обмеження (наприклад, перевірено через @SpamBot)."""
        if not data.confirm:
            raise HTTPException(422, "Підтвердьте, що обмеження Telegram знято")
        await write_transaction(db)
        now = utc_now()
        reasons = list(await db.scalars(update(CoordinatorRestriction).where(
            CoordinatorRestriction.scope == "account", CoordinatorRestriction.subject_id == account_id,
            CoordinatorRestriction.reason.in_(MANUAL_RECOVERY), CoordinatorRestriction.recovered_at.is_(None),
        ).values(recovered_at=now).returning(CoordinatorRestriction.reason)))
        if not reasons:
            raise HTTPException(409, "Для акаунта немає обмеження, що потребує підтвердження")
        if any(reason in RESTRICTION_ANTISPAM for reason in reasons):
            # Підтвердження оператора — джерело антиспам-статусу; той самий стан бачать усі модулі.
            await record_antispam(db, account_id, "clear", "manual", now=now)
        await db.commit()
        return {"account_id": account_id, "recovered_at": stamp(now)}

    @router.get("/stats/groups")
    async def stats_groups(filters: Annotated[GroupFilters, Query()], db: DB):
        now = utc_now()
        statement = group_query().where(*group_conditions(filters))
        total = await db.scalar(select(func.count()).select_from(statement.subquery()))
        column = {"title": func.gramgpt_casefold(TelegramChat.title), "category": group_category(),
                  "date": func.coalesce(MailingGroupCategory.updated_at, MailingExcludedGroup.created_at)}[filters.sort]
        order = column.desc() if filters.order == "desc" else column.asc()
        rows = await group_rows(db, statement.order_by(order, TelegramChat.telegram_chat_id)
                                .limit(filters.limit).offset(filters.offset), now)
        return {"total": total, "rows": rows}

    @router.get("/stats/groups/ids")
    async def stats_group_ids(db: DB, category: Literal[CATEGORIES] = "verified",
                              limit: Annotated[int, Query(ge=1, le=100)] = 100):
        statement = group_query().where(group_category() == category).order_by(TelegramChat.title, TelegramChat.telegram_chat_id)
        ids = [row.chat_id for row in await db.execute(statement.limit(limit))]
        total = await db.scalar(select(func.count()).select_from(group_query().where(group_category() == category).subquery()))
        return {"chat_ids": ids, "total": total}

    @router.put("/stats/groups/{chat_id}/category")
    async def change_category(chat_id: int, data: CategoryInput, db: DB):
        await write_transaction(db)
        chat = await db.get(TelegramChat, chat_id)
        if chat is None or chat.chat_type not in GROUPS:
            raise HTTPException(404, "Групу не знайдено")
        now = utc_now()
        reason = data.reason or "manual"
        if data.category == "blacklist":
            await exclude_mailing_sources(db, [chat_id], "manual", now)
            await db.execute(delete(MailingGroupCategory).where(MailingGroupCategory.chat_id == chat_id))
        else:
            # Вихід із чорного списку не відновлює погодження групи: його потрібно надати повторно.
            await db.execute(delete(MailingExcludedGroup).where(MailingExcludedGroup.chat_id == chat_id))
            await set_category(db, chat_id, data.category, reason, manual=True, now=now)
        await db.commit()
        return {"chat_id": chat_id, "category": data.category, "reason": reason, "manual": True}

    @router.delete("/stats/groups/{chat_id}/category", status_code=200)
    async def reset_category(chat_id: int, db: DB):
        await write_transaction(db)
        await db.execute(delete(MailingGroupCategory).where(MailingGroupCategory.chat_id == chat_id))
        await db.commit()
        return {"chat_id": chat_id, "category": "blacklist" if await db.get(MailingExcludedGroup, chat_id) else "unchecked"}

    @router.get("/stats/export")
    async def stats_export(filters: Annotated[ExportFilters, Query()], db: DB):
        now = utc_now()
        if filters.kind == "all" and filters.state == "reserve":
            fields = PUBLICATION_FIELDS
            statement = reserve_query(filters).order_by(MailingAssignment.run_id.desc(), MailingAssignment.chat_id)

            async def rows():
                result = await db.stream(statement)
                async for row in result:
                    yield reserve_row(row)
        elif filters.kind == "all":
            fields = PUBLICATION_FIELDS
            statement = publication_query(now).where(*filters.scope()).order_by(*sort_columns(filters, now))

            async def rows():
                offset, seen = 0, set()
                while True:
                    batch = (await db.execute(statement.limit(500).offset(offset))).all()
                    if not batch:
                        return
                    for row in batch:
                        if row.plan_id not in seen:
                            seen.add(row.plan_id)
                            yield publication_row(row)
                    offset += len(batch)
        else:
            fields = GROUP_FIELDS
            if filters.kind == "successful":
                success = publication_query(now).where(*filters.scope(with_state=False)).subquery()
                ids = select(success.c.chat_id).where(success.c.state.in_(SUCCESS))
                statement = group_query().where(TelegramChat.telegram_chat_id.in_(ids))
            elif filters.kind == "selected":
                if not filters.chat_ids:
                    raise HTTPException(422, "Виберіть групи для експорту")
                statement = group_query().where(TelegramChat.telegram_chat_id.in_(filters.chat_ids))
            else:
                category = filters.kind
                statement = group_query().where(group_category() == category)
            statement = statement.order_by(TelegramChat.title, TelegramChat.telegram_chat_id)

            async def rows():
                offset, seen = 0, set()
                while True:
                    batch = await group_rows(db, statement.limit(500).offset(offset), now)
                    if not batch:
                        return
                    for row in batch:
                        if row["chat_id"] not in seen:
                            seen.add(row["chat_id"])
                            yield row
                    offset += len(batch)

        name = f"chat-mailings-{filters.kind}.{filters.format}"
        if filters.format == "xlsx":
            content = stream_xlsx(rows(), fields, sheet_name="Chat Mailings")
        else:
            async def content_rows():
                if filters.format == "csv":
                    yield "﻿" + csv_line(fields)
                async for row in rows():
                    if filters.format == "csv":
                        yield csv_line(row[key] for key in fields)
                    else:
                        yield f"{row['link'] or row['chat_id']}\n"
            content = content_rows()
        media = "text/plain; charset=utf-8" if filters.format == "txt" else MEDIA_TYPES[filters.format]
        return StreamingResponse(content, media_type=media,
                                 headers={"Content-Disposition": f"attachment; filename={name}"})

    return router


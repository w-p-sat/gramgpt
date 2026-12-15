from datetime import timedelta, timezone
from uuid import uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import aliased

from mailing_formats import MEDIA_APPROVALS, MEDIA_RIGHTS
from mailing_groups import (
    account_daily_allowed, assigned_account_allowed, group_rejected, membership_hold, snapshot_account_value,
)
from mailing_models import (
    MailingAssignment, MailingExcludedGroup, MailingMedia, MailingRun, MailingRunAccount, MailingSlot,
    MailingSourceApproval,
)
from models import (
    CoordinatorTask, PublicationDraft, PublicationPlan, PublicationTemplate,
    TelegramAccount, TelegramAccountChat, TelegramChat,
)
from work_hours import work_hours_allow


OPEN_PLANS = ("planned", "processing")


class MailingMaterialError(ValueError):
    def __init__(self, category: str):
        super().__init__(category)
        self.category = category


async def exclude_mailing_sources(db, chat_ids, reason, now):
    if not chat_ids:
        return
    await db.execute(insert(MailingExcludedGroup).on_conflict_do_nothing(), [
        {"chat_id": identity, "reason": reason, "created_at": now} for identity in chat_ids
    ])
    await db.execute(update(MailingSourceApproval).where(
        MailingSourceApproval.chat_id.in_(chat_ids),
    ).values(enabled=False, revision=uuid4().hex))


def _is_mailing():
    return select(MailingSlot.plan_id).where(MailingSlot.plan_id == PublicationPlan.id).correlate(PublicationPlan).exists()


def mailing_plan_current(now):
    approved = (
        select(MailingSlot.plan_id)
        .join(MailingSourceApproval, MailingSourceApproval.chat_id == PublicationPlan.chat_id)
        .join(TelegramChat, TelegramChat.telegram_chat_id == PublicationPlan.chat_id)
        .join(PublicationDraft, PublicationDraft.id == PublicationPlan.draft_id)
        .join(PublicationTemplate, PublicationTemplate.id == PublicationDraft.template_id)
        .outerjoin(MailingMedia, MailingMedia.id == MailingSlot.media_id)
        .where(
            MailingSlot.plan_id == PublicationPlan.id, MailingSlot.expires_at >= now,
            MailingSourceApproval.enabled.is_(True), MailingSourceApproval.revision == MailingSlot.source_revision,
            MailingSourceApproval.policy_updated_at == PublicationPlan.policy_updated_at,
            TelegramChat.chat_type.in_(("group", "supergroup")),
            MailingSlot.template_updated_at == PublicationTemplate.updated_at,
            ~select(MailingExcludedGroup.chat_id).where(
                MailingExcludedGroup.chat_id == PublicationPlan.chat_id,
            ).correlate(PublicationPlan).exists(),
            ~group_rejected(),
            or_(MailingSlot.media_id.is_(None), (
                (MailingMedia.sha256 == MailingSlot.media_sha256) &
                or_(*((MailingMedia.kind == kind) & getattr(MailingSourceApproval, field).is_(True)
                      for kind, field in MEDIA_APPROVALS.items()))
            )),
        ).correlate(PublicationPlan).exists()
    )
    return or_(~_is_mailing(), approved)


def mailing_plan_paused():
    """Публікація належить призупиненому запуску: вона чекає відновлення й не втрачає актуальності."""
    return select(MailingSlot.plan_id).join(MailingRun).where(
        MailingSlot.plan_id == PublicationPlan.id, MailingRun.status == "paused",
    ).correlate(PublicationPlan).exists()


def mailing_dispatch_allowed():
    active = select(MailingSlot.plan_id).join(MailingRun).where(
        MailingSlot.plan_id == PublicationPlan.id, MailingRun.status == "running",
    ).correlate(PublicationPlan).exists()
    return or_(~_is_mailing(), active)


def mailing_task_capacity():
    run_id = select(MailingSlot.run_id).where(
        MailingSlot.plan_id == CoordinatorTask.publication_id,
    ).correlate(CoordinatorTask).scalar_subquery()
    running_task = aliased(CoordinatorTask)
    running = select(func.count()).select_from(running_task).join(
        MailingSlot, MailingSlot.plan_id == running_task.publication_id,
    ).where(running_task.status == "running", MailingSlot.run_id == run_id).scalar_subquery()
    limit = select(func.coalesce(MailingRun.snapshot["task_concurrency"].as_integer(), 8)).where(
        MailingRun.id == run_id,
    ).scalar_subquery()
    return or_(run_id.is_(None), running < limit)


def mailing_account_allowed(now=None):
    scoped = select(MailingSlot.plan_id).where(
        MailingSlot.plan_id == CoordinatorTask.publication_id,
    ).correlate(CoordinatorTask).exists()
    eligible = select(MailingRunAccount.account_id).join(
        MailingSlot, MailingSlot.run_id == MailingRunAccount.run_id,
    ).outerjoin(MailingMedia, MailingMedia.id == MailingSlot.media_id).join(
        TelegramAccountChat, (TelegramAccountChat.account_id == MailingRunAccount.account_id)
        & (TelegramAccountChat.telegram_chat_id == CoordinatorTask.chat_id),
    ).where(
        MailingSlot.plan_id == CoordinatorTask.publication_id,
        MailingRunAccount.account_id == TelegramAccount.id,
        assigned_account_allowed(MailingSlot.run_id, CoordinatorTask.chat_id, TelegramAccount.id),
        ~membership_hold(TelegramAccount.id, CoordinatorTask.chat_id),
        *([account_daily_allowed(MailingSlot.run_id, TelegramAccount.id, now)] if now is not None else []),
        or_(
            MailingSlot.media_id.is_(None),
            *((MailingMedia.kind == kind) & TelegramAccountChat.rights[field].as_boolean().is_(True)
              for kind, field in MEDIA_RIGHTS.items()),
        ),
    ).correlate(CoordinatorTask, TelegramAccount).exists()
    return or_(~scoped, eligible)


def snapshot_pace(snapshot, account_id):
    """Чинний темп акаунта зі знімка запуску; старі знімки містять лише значення у хвилинах."""
    pace = (snapshot.get("account_pace") or {}).get(str(account_id)) or {}
    interval = pace.get("interval_seconds")
    if interval is None:
        interval = snapshot.get("account_min_interval_seconds")
    if interval is None:
        interval = snapshot.get("account_min_interval_minutes", 0) * 60
    group_interval = snapshot.get("min_interval_seconds") or snapshot.get("min_interval_minutes", 1) * 60
    hours = pace.get("hours") if pace.get("hours") is not None else snapshot.get("hours")
    return {"interval_seconds": interval, "group_interval_seconds": group_interval, "hours": hours}


def mailing_account_pace(now):
    interval = select(func.coalesce(
        snapshot_account_value("interval_seconds", TelegramAccount.id),
        MailingRun.snapshot["account_min_interval_seconds"].as_integer(),
        MailingRun.snapshot["account_min_interval_minutes"].as_integer() * 60,
    )).join(
        MailingSlot, MailingSlot.run_id == MailingRun.id,
    ).where(MailingSlot.plan_id == CoordinatorTask.publication_id).correlate(
        CoordinatorTask, TelegramAccount).scalar_subquery()
    recent = select(PublicationPlan.id).where(
        PublicationPlan.account_id == TelegramAccount.id, PublicationPlan.chat_id != CoordinatorTask.chat_id,
        PublicationPlan.status.in_(("processing", "published", "review")), PublicationPlan.dry_run.is_(False),
        func.julianday(now) - func.julianday(func.coalesce(PublicationPlan.finished_at, PublicationPlan.started_at))
        < interval / 86400.0,
    ).correlate(CoordinatorTask, TelegramAccount).exists()
    return or_(func.coalesce(interval, 0) == 0, ~recent)


async def finish_mailing_runs(db, now, *, plan_id=None):
    has_work = select(MailingSlot.plan_id).join(PublicationPlan).where(
        MailingSlot.run_id == MailingRun.id, PublicationPlan.status.in_(OPEN_PLANS),
    ).correlate(MailingRun).exists()
    ready = [MailingRun.status.in_(("running", "paused")), ~has_work]
    if plan_id is not None:
        ready.append(MailingRun.id == select(MailingSlot.run_id).where(MailingSlot.plan_id == plan_id).scalar_subquery())
    if await db.scalar(select(MailingRun.id).where(*ready).limit(1)) is not None:
        await db.execute(update(MailingRun).where(*ready).values(status="completed", finished_at=now))


def fits_hours(hours, instant):
    return hours is None or work_hours_allow(hours["timezone"], hours["windows"], instant.replace(tzinfo=timezone.utc))


async def respects_interval(db, chat_id, at, seconds, *, plan_id=None):
    gap = timedelta(seconds=seconds)
    effective = func.coalesce(PublicationPlan.started_at, PublicationPlan.scheduled_at)
    statuses = ("processing", "published", "review") if plan_id is not None else (
        "planned", "processing", "published", "review",
    )
    stmt = select(PublicationPlan.id).where(
        PublicationPlan.chat_id == chat_id, PublicationPlan.status.in_(statuses), PublicationPlan.dry_run.is_(False),
        effective > at - gap, effective < at + gap,
    )
    if plan_id is not None:
        stmt = stmt.where(PublicationPlan.id != plan_id)
    return not await db.scalar(stmt.limit(1))


async def respects_account_interval(db, account_id, chat_id, at, seconds, *, plan_id=None):
    gap = timedelta(seconds=seconds)
    if plan_id is not None:
        effective = func.coalesce(PublicationPlan.finished_at, PublicationPlan.started_at)
        query = select(PublicationPlan.id).where(
            PublicationPlan.id != plan_id, PublicationPlan.account_id == account_id,
            PublicationPlan.status.in_(("processing", "published", "review")),
        )
    else:
        effective = func.coalesce(PublicationPlan.finished_at, PublicationPlan.started_at, PublicationPlan.scheduled_at)
        assigned = select(MailingAssignment.chat_id).join(
            MailingSlot, MailingSlot.run_id == MailingAssignment.run_id,
        ).where(
            MailingSlot.plan_id == PublicationPlan.id, MailingAssignment.chat_id == PublicationPlan.chat_id,
            MailingAssignment.account_id == account_id,
        ).correlate(PublicationPlan).exists()
        query = select(PublicationPlan.id).where(or_(
            (PublicationPlan.status == "planned") & assigned,
            PublicationPlan.status.in_(("processing", "published", "review")) &
            (PublicationPlan.account_id == account_id),
        ))
    return not await db.scalar(query.where(
        PublicationPlan.chat_id != chat_id, PublicationPlan.dry_run.is_(False),
        effective > at - gap, effective < at + gap,
    ).limit(1))

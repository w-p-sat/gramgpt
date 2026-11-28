from datetime import timedelta, timezone

from sqlalchemy import func, or_, select, update

from mailing_models import MailingMedia, MailingRun, MailingRunAccount, MailingSlot, MailingSourceApproval
from models import (
    CoordinatorTask, PublicationDraft, PublicationPlan, PublicationTemplate,
    TelegramAccount, TelegramAccountChat, TelegramChat,
)
from work_hours import work_hours_allow


OPEN_PLANS = ("planned", "processing")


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
            or_(MailingSlot.media_id.is_(None), (
                (MailingMedia.sha256 == MailingSlot.media_sha256) &
                or_((MailingMedia.kind == "photo") & MailingSourceApproval.allow_photo.is_(True),
                    (MailingMedia.kind == "video") & MailingSourceApproval.allow_video.is_(True))
            )),
        ).correlate(PublicationPlan).exists()
    )
    return or_(~_is_mailing(), approved)


def mailing_dispatch_allowed():
    active = select(MailingSlot.plan_id).join(MailingRun).where(
        MailingSlot.plan_id == PublicationPlan.id, MailingRun.status == "running",
    ).correlate(PublicationPlan).exists()
    return or_(~_is_mailing(), active)


def mailing_account_allowed():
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
        or_(
            MailingSlot.media_id.is_(None),
            (MailingMedia.kind == "photo") & TelegramAccountChat.rights["can_send_photos"].as_boolean().is_(True),
            (MailingMedia.kind == "video") & TelegramAccountChat.rights["can_send_videos"].as_boolean().is_(True),
        ),
    ).correlate(CoordinatorTask, TelegramAccount).exists()
    return or_(~scoped, eligible)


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


async def respects_interval(db, chat_id, at, minutes, *, plan_id=None):
    gap = timedelta(minutes=minutes)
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

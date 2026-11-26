import asyncio

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from automation_control import automation_allowed
from coordinator_service import account_coordinator
from models import (
    CoordinatorTask, PublicationDraft, PublicationPlan, RecruitingSourcePolicy, TelegramAccount,
    TelegramAccountAvailability, TelegramAccountChat, TelegramChat,
)
from publication_plans_api import publication_day_bounds
from publication_rules import current_publication
from telegram_service import PublicationNotSent, publish_recruiting_announcement
from vacancy_api import utc_now


def publishing_account(task: CoordinatorTask):
    rights = TelegramAccountChat.rights
    return (
        select(TelegramAccount.phone)
        .join(TelegramAccountChat, TelegramAccountChat.account_id == TelegramAccount.id)
        .join(TelegramChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id)
        .outerjoin(TelegramAccountAvailability, TelegramAccountAvailability.account_id == TelegramAccount.id)
        .where(
            TelegramAccount.id == task.account_id, TelegramAccount.enabled.is_(True),
            TelegramAccount.status == "connected", TelegramAccount.role == "recruiting",
            or_(TelegramAccountAvailability.account_id.is_(None), TelegramAccountAvailability.state == "available"),
            TelegramChat.telegram_chat_id == task.chat_id, TelegramAccountChat.active.is_(True),
            rights["can_read"].as_boolean().is_(True),
            or_(
                and_(TelegramChat.chat_type == "channel", rights["can_post"].as_boolean().is_(True)),
                and_(TelegramChat.chat_type.in_(("group", "supergroup")), rights["can_send_text"].as_boolean().is_(True)),
            ),
        )
    )


async def update_publication_outcome(
    db: AsyncSession, plan_id: int, expected_status: str, status: str, message_id: int | None = None,
) -> None:
    await db.execute(update(PublicationPlan).where(
        PublicationPlan.id == plan_id, PublicationPlan.status == expected_status,
    ).values(status=status, telegram_message_id=message_id, finished_at=utc_now()))
    await db.commit()


async def run_publication_task(db: AsyncSession, task: CoordinatorTask) -> None:
    plan_id = task.publication_id
    row = (await db.execute(
        select(PublicationPlan, PublicationDraft.text, RecruitingSourcePolicy)
        .join(PublicationDraft, PublicationDraft.id == PublicationPlan.draft_id)
        .join(RecruitingSourcePolicy, RecruitingSourcePolicy.telegram_chat_id == PublicationPlan.chat_id)
        .where(PublicationPlan.id == plan_id, PublicationPlan.chat_id == task.chat_id)
    )).one_or_none()
    if row is None:
        raise ValueError("Publication has no matching approved plan")
    plan, text, policy = row
    if plan.status != "planned" or not text.strip() or len(text) > 4096:
        await update_publication_outcome(db, plan_id, "planned", "failed")
        raise ValueError("Publication content is unavailable")
    settings = await asyncio.to_thread(account_coordinator.get_settings)
    now = utc_now()
    start, end = publication_day_bounds(now, policy.timezone)
    quota = min(policy.max_posts_per_day, settings["maxPostsPerGroupPerDay"])
    usage = PublicationPlan.__table__.alias("publication_usage")
    daily_usage = select(func.count()).select_from(usage).where(
        usage.c.chat_id == task.chat_id, usage.c.id != plan_id,
        usage.c.dry_run.is_(False), usage.c.status.in_(("processing", "published", "review")),
        usage.c.started_at >= start, usage.c.started_at < end,
    ).scalar_subquery()
    account = publishing_account(task)
    dry_run = plan.dry_run
    reserved = await db.scalar(update(PublicationPlan).where(
        PublicationPlan.id == plan_id, PublicationPlan.status == "planned", PublicationPlan.scheduled_at <= now,
        current_publication(now), account.exists(), automation_allowed(), daily_usage < quota,
    ).values(
        status="simulated" if dry_run else "processing", account_id=task.account_id,
        started_at=now, finished_at=now if dry_run else None,
    ).returning(PublicationPlan.id))
    if reserved is None:
        await update_publication_outcome(db, plan_id, "planned", "failed")
        raise ValueError("Publication permission, account access, vacancy or limit changed")
    await db.commit()
    if dry_run:
        return

    async def can_send() -> bool:
        allowed = await db.scalar(select(PublicationPlan.id).where(
            PublicationPlan.id == plan_id, PublicationPlan.status == "processing",
            current_publication(utc_now()), account.exists(), automation_allowed(),
        ))
        await db.rollback()
        return allowed is not None

    try:
        phone = await db.scalar(account)
        await db.rollback()
        if phone is None:
            raise PublicationNotSent("Recruiting account is unavailable")
        message_id = await publish_recruiting_announcement(phone, task.chat_id, text, can_send)
    except PublicationNotSent:
        await update_publication_outcome(db, plan_id, "processing", "failed")
        raise
    except (Exception, asyncio.CancelledError):
        await update_publication_outcome(db, plan_id, "processing", "review")
        raise
    await update_publication_outcome(db, plan_id, "processing", "published", message_id=message_id)

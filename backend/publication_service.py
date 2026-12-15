import asyncio

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from telethon.errors import FloodWaitError, SlowModeWaitError

from automation_control import automation_allowed
from coordinator_service import account_coordinator
from mailing_formats import MEDIA_RIGHTS, format_mailing_text
from mailing_groups import (
    GROUP_AMBIGUOUS, GROUP_FORBIDDEN, MailingAccountBlocked, account_daily_allowed, assigned_account_allowed,
    membership_hold, record_failure, rules_forbid_ads, schedule_check, telegram_error_code, telegram_failure,
)
from mailing_media import available_media, media_path
from mailing_topics import TOPIC_FAILURES, confirmed_topic, note_topic_failure
from mailing_models import (
    MailingGroupCategory, MailingMedia, MailingRun, MailingRunAccount, MailingSlot, MailingSourceApproval,
)
from mailing_rules import (
    MailingMaterialError, finish_mailing_runs, fits_hours, mailing_dispatch_allowed,
    mailing_plan_current, respects_account_interval, respects_interval, snapshot_pace,
)
from models import (
    CoordinatorRoleWorkHours, CoordinatorTask, PublicationDraft, PublicationPlan, RecruitingSourcePolicy,
    TelegramAccount, TelegramAccountAvailability, TelegramAccountChat, TelegramAccountWorkHours, TelegramChat,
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
            TelegramAccount.status == "connected",
            or_(TelegramAccount.role == "recruiting", select(MailingRunAccount.account_id)
                .join(MailingSlot, MailingSlot.run_id == MailingRunAccount.run_id)
                .where(MailingSlot.plan_id == task.publication_id,
                       MailingRunAccount.account_id == TelegramAccount.id).correlate(TelegramAccount).exists()),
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
    *, pause_for_local_error: int | None = None, reason: str | None = None,
) -> None:
    now = utc_now()
    updated = await db.scalar(update(PublicationPlan).where(
        PublicationPlan.id == plan_id, PublicationPlan.status == expected_status,
    ).values(status=status, telegram_message_id=message_id, finished_at=now).returning(PublicationPlan.id))
    if updated is not None and reason is not None:
        await db.execute(update(MailingSlot).where(MailingSlot.plan_id == plan_id).values(failure_reason=reason))
    if updated is not None and status == "published" and message_id is not None:
        await db.execute(schedule_check(plan_id, now))
    if updated is not None and pause_for_local_error is not None:
        await db.execute(update(MailingRun).where(
            MailingRun.id == pause_for_local_error, MailingRun.status == "running",
            MailingRun.snapshot["skip_noncritical_errors"].as_boolean().is_(False),
        ).values(status="paused", paused_at=now))
    await finish_mailing_runs(db, now, plan_id=plan_id)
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
    slot = await db.get(MailingSlot, plan_id)
    text_format = slot.text_format if slot else "plain"
    run_id, media_id = (slot.run_id, slot.media_id) if slot else (None, None)
    media = await db.get(MailingMedia, media_id) if media_id else None
    attachment = {"attachment": media_path(media), "media_kind": media.kind} if media else {}

    async def requeue_paused():
        if run_id is None:
            return False
        paused = select(MailingRun.id).where(MailingRun.id == run_id, MailingRun.status == "paused").exists()
        if not await db.scalar(select(paused)):
            return False
        requeued = await db.scalar(update(CoordinatorTask).where(
            CoordinatorTask.id == task.id, CoordinatorTask.status == "running",
            CoordinatorTask.attempts == task.attempts, paused,
        ).values(status="pending", started_at=None, attempts=task.attempts - 1).returning(CoordinatorTask.id))
        if requeued is None:
            return False
        await db.commit()
        return True

    async def ads_forbidden():
        """Чинні правила групи забороняють рекламу, і оператор не підтвердив групу вручну."""
        current = await db.get(RecruitingSourcePolicy, task.chat_id, populate_existing=True)
        if current is None or not rules_forbid_ads(current.rules):
            return False
        category = await db.get(MailingGroupCategory, task.chat_id, populate_existing=True)
        return not (category and category.manual and category.category == "verified")

    async def campaign_ready(now):
        if run_id is None:
            return True
        if await ads_forbidden():
            return False
        run = await db.get(MailingRun, run_id, populate_existing=True)
        approval = await db.get(MailingSourceApproval, task.chat_id, populate_existing=True)
        if not run or run.status != "running" or not approval:
            return False
        pace = snapshot_pace(run.snapshot, task.account_id)
        if not fits_hours(pace["hours"], now) or not fits_hours(approval.hours, now):
            return False
        if not await db.get(MailingRunAccount, (run.id, task.account_id)):
            return False
        if not await db.scalar(select(and_(
            assigned_account_allowed(run.id, task.chat_id, task.account_id),
            account_daily_allowed(run.id, task.account_id, now, exclude_plan=plan_id),
            # Новий учасник не публікує, доки не завершено перевірку після вступу.
            ~membership_hold(task.account_id, task.chat_id),
        ))):
            return False
        hours = (await db.get(TelegramAccountWorkHours, task.account_id, populate_existing=True)
                 or await db.get(CoordinatorRoleWorkHours, "recruiting", populate_existing=True))
        if hours and not fits_hours({"timezone": hours.timezone, "windows": hours.windows}, now):
            return False
        interval = max(approval.min_interval_minutes * 60, pace["group_interval_seconds"])
        if not await respects_interval(db, task.chat_id, now, interval, plan_id=plan_id):
            return False
        account_interval = pace["interval_seconds"]
        if account_interval and not await respects_account_interval(
            db, task.account_id, task.chat_id, now, account_interval, plan_id=plan_id,
        ):
            return False
        if media_id:
            current_media = await db.get(MailingMedia, media_id, populate_existing=True)
            membership = await db.get(TelegramAccountChat, (task.account_id, task.chat_id), populate_existing=True)
            permission = MEDIA_RIGHTS.get(attachment.get("media_kind"))
            return bool(current_media and membership and membership.rights.get(permission) is True
                        and await asyncio.to_thread(available_media, current_media))
        return True

    if plan.status == "planned" and await requeue_paused():
        return
    if plan.status != "planned":
        raise ValueError("Publication content is unavailable")
    displayed, _ = format_mailing_text(text, text_format)
    photo_only = media is not None and media.kind == "photo" and text == ""
    if (not displayed.strip() and not photo_only) or len(displayed.encode("utf-16-le")) // 2 > (1024 if media_id else 4096):
        await update_publication_outcome(db, plan_id, "planned", "failed", pause_for_local_error=run_id,
                                         reason="content_invalid")
        if run_id is not None:
            raise MailingMaterialError("content_invalid")
        raise ValueError("Publication content is unavailable")
    if media_id and (media is None or not await asyncio.to_thread(available_media, media)):
        await update_publication_outcome(db, plan_id, "planned", "failed", pause_for_local_error=run_id,
                                         reason="media_unavailable")
        raise MailingMaterialError("media_unavailable")
    settings = await asyncio.to_thread(account_coordinator.get_settings)
    now = utc_now()
    if run_id is not None and await ads_forbidden():
        # Заборона реклами діє і під час виконання, а не лише в симуляції.
        await update_publication_outcome(db, plan_id, "planned", "failed", reason="ads_forbidden")
        await record_failure(db, plan_id, task.chat_id, "ads_forbidden", "group")
        await db.commit()
        raise MailingMaterialError("ads_forbidden")
    if not await campaign_ready(now):
        if await requeue_paused():
            return
        await update_publication_outcome(db, plan_id, "planned", "failed", reason="campaign_checks")
        raise ValueError("Campaign checks failed")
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
        current_publication(now), mailing_plan_current(now), mailing_dispatch_allowed(),
        account.exists(), automation_allowed(), daily_usage < quota,
    ).values(
        status="simulated" if dry_run else "processing", account_id=task.account_id,
        started_at=now, finished_at=now if dry_run else None,
    ).returning(PublicationPlan.id))
    if reserved is None:
        if await requeue_paused():
            return
        await update_publication_outcome(db, plan_id, "planned", "failed", reason="limit_changed")
        raise ValueError("Publication permission, account access, vacancy or limit changed")
    if dry_run and slot:
        await finish_mailing_runs(db, now, plan_id=plan_id)
    await db.commit()
    if dry_run:
        return

    async def can_send() -> bool:
        now = utc_now()
        ready = await campaign_ready(now)
        allowed = await db.scalar(select(PublicationPlan.id).where(
            PublicationPlan.id == plan_id, PublicationPlan.status == "processing",
            current_publication(now), mailing_plan_current(now), mailing_dispatch_allowed(),
            account.exists(), automation_allowed(),
        ))
        await db.rollback()
        return ready and allowed is not None

    topic_id = None
    try:
        phone = await db.scalar(account)
        topic_id = await confirmed_topic(db, task.chat_id)
        if slot and topic_id is not None:
            # Гілка фіксується в слоті до надсилання: журнал показує, куди саме адресовано публікацію.
            await db.execute(update(MailingSlot).where(MailingSlot.plan_id == plan_id).values(topic_id=topic_id))
            await db.commit()
        else:
            await db.rollback()
        if phone is None:
            raise PublicationNotSent("Recruiting account is unavailable")
        formatting = {"text_format": text_format} if text_format != "plain" else {}
        if topic_id is not None:
            formatting["topic_id"] = topic_id
        message_id = await publish_recruiting_announcement(phone, task.chat_id, text, can_send, **attachment, **formatting)
    except PublicationNotSent as error:
        reason = error.source_reason or "not_sent"
        if reason in TOPIC_FAILURES:
            await note_topic_failure(db, task.chat_id, topic_id, reason, utc_now())
        if run_id is not None:
            scope = ("group" if reason in GROUP_FORBIDDEN else "ambiguous" if reason in GROUP_AMBIGUOUS
                     else "topic" if reason in TOPIC_FAILURES else "account")
            await record_failure(db, plan_id, task.chat_id, reason, scope)
        await update_publication_outcome(db, plan_id, "processing", "failed", reason=reason if slot else None)
        raise
    except (FloodWaitError, SlowModeWaitError) as error:
        if run_id is None:
            await update_publication_outcome(db, plan_id, "processing", "review")
        else:
            await db.execute(update(MailingSlot).where(MailingSlot.plan_id == plan_id).values(
                failure_reason="slow_mode" if isinstance(error, SlowModeWaitError) else "flood_wait",
            ))
            await db.commit()
        raise
    except Exception as error:
        if slot:
            # Код відповіді Telegram зберігається для діагностики в журналі запуску.
            await db.execute(update(MailingSlot).where(MailingSlot.plan_id == plan_id).values(
                telegram_error=telegram_error_code(error)))
        # Відмова Telegram означає, що повідомлення точно не надіслано; інакше результат невідомий.
        failure = telegram_failure(error) if run_id is not None else None
        if failure is None:
            await update_publication_outcome(db, plan_id, "processing", "review",
                                             reason="unknown_outcome" if slot else None)
            raise
        reason, scope = failure
        if scope == "topic":
            await note_topic_failure(db, task.chat_id, topic_id, reason, utc_now())
        await record_failure(db, plan_id, task.chat_id, reason, scope)
        await update_publication_outcome(db, plan_id, "processing", "failed", reason=reason)
        if scope == "account":
            raise MailingAccountBlocked(reason) from error
        raise
    except asyncio.CancelledError:
        await update_publication_outcome(db, plan_id, "processing", "review", reason="unknown_outcome" if slot else None)
        raise
    await update_publication_outcome(db, plan_id, "processing", "published", message_id=message_id)

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator_service import account_coordinator
from models import (
    Candidate, CandidateInquiry, CandidateInquiryAnalysis, CoordinatorTask, CoordinatorTaskActivity, MonitoredPost,
    PublicationPlan, TelegramAccount, TelegramAccountAvailability, TelegramChat, TelegramSourcePermission,
)
from work_hours import local_day_bounds


def published_count(*criteria):
    return select(func.count()).select_from(PublicationPlan).where(
        PublicationPlan.status == "published", *criteria,
    ).scalar_subquery()


def inquiry_count(now: datetime, *criteria):
    return (
        select(func.count()).select_from(CandidateInquiry)
        .join(Candidate, Candidate.telegram_user_id == CandidateInquiry.telegram_user_id)
        .where(Candidate.expires_at > now, *criteria)
        .scalar_subquery()
    )


async def dashboard_metrics(db: AsyncSession, zone: ZoneInfo) -> dict:
    instant = datetime.now(timezone.utc)
    now = instant.replace(tzinfo=None)
    day = instant.astimezone(zone).date()
    days = [day - timedelta(days=offset) for offset in range(6, -1, -1)]
    totals = [
        select(func.count()).select_from(TelegramAccount).scalar_subquery(),
        select(func.count()).select_from(PublicationPlan).where(
            PublicationPlan.status.in_(("planned", "processing")),
        ).scalar_subquery(),
        published_count(),
        inquiry_count(now),
        select(func.count()).select_from(TelegramAccountAvailability)
        .join(TelegramAccount, TelegramAccount.id == TelegramAccountAvailability.account_id)
        .where(TelegramAccountAvailability.state == "available", TelegramAccount.enabled.is_(True))
        .scalar_subquery(),
    ]
    for date in days:
        start, end = local_day_bounds(date, zone)
        totals.extend((
            published_count(PublicationPlan.finished_at >= start, PublicationPlan.finished_at < end),
            inquiry_count(now, CandidateInquiry.received_at >= start, CandidateInquiry.received_at < end),
        ))
    values = (await db.execute(select(*totals))).one()
    return {
        "accounts": values[0], "active_campaigns": values[1], "messages_sent": values[2], "leads": values[3],
        "available_accounts": values[4], "server_status": "online", "last_update": instant,
        "activity": [
            {"day": date.isoformat(), "messages": values[5 + 2 * index], "leads": values[6 + 2 * index]}
            for index, date in enumerate(days)
        ],
        "recent_activity": await account_coordinator.task_activity(db, limit=6),
    }


async def account_metrics(db: AsyncSession) -> list[dict]:
    tasks = select(
        CoordinatorTask.account_id,
        func.sum(case((CoordinatorTask.status == "completed", 1), else_=0)).label("completed"),
        func.sum(case((CoordinatorTask.status == "pending", 1), else_=0)).label("pending"),
        func.sum(case((CoordinatorTask.status == "running", 1), else_=0)).label("running"),
    ).where(CoordinatorTask.account_id.is_not(None)).group_by(CoordinatorTask.account_id).subquery()
    activity = select(
        CoordinatorTaskActivity.account_id,
        func.count(CoordinatorTaskActivity.error_category).label("errors"),
        func.sum(case((
            or_(CoordinatorTaskActivity.error_category.is_(None), CoordinatorTaskActivity.error_category != "interrupted"),
            CoordinatorTaskActivity.duration_ms,
        ), else_=0)).label("duration_ms"),
    ).where(CoordinatorTaskActivity.account_id.is_not(None)).group_by(CoordinatorTaskActivity.account_id).subquery()
    rows = await db.execute(
        select(
            TelegramAccount.id, TelegramAccount.name, TelegramAccount.role, TelegramAccount.enabled,
            TelegramAccountAvailability.state, TelegramAccountAvailability.last_success_at,
            tasks.c.completed, tasks.c.pending, tasks.c.running, activity.c.errors, activity.c.duration_ms,
        )
        .select_from(TelegramAccount)
        .outerjoin(TelegramAccountAvailability)
        .outerjoin(tasks, tasks.c.account_id == TelegramAccount.id)
        .outerjoin(activity, activity.c.account_id == TelegramAccount.id)
        .order_by(TelegramAccount.name, TelegramAccount.id)
    )
    return [
        {
            "account_id": row.id, "name": row.name, "role": row.role, "enabled": row.enabled,
            "availability": row.state or "unknown",
            "last_success_at": row.last_success_at.replace(tzinfo=timezone.utc) if row.last_success_at else None,
            "completed": row.completed or 0, "pending": row.pending or 0, "running": row.running or 0,
            "errors": row.errors or 0, "duration_ms": row.duration_ms or 0,
        }
        for row in rows
    ]


async def source_metrics(db: AsyncSession) -> list[dict]:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    messages = (
        select(MonitoredPost.telegram_chat_id.label("chat_id"), func.count(MonitoredPost.post_id.distinct()).label("messages"))
        .join(TelegramSourcePermission, TelegramSourcePermission.telegram_chat_id == MonitoredPost.telegram_chat_id)
        .where(TelegramSourcePermission.operation == "monitoring", TelegramSourcePermission.allowed.is_(True))
        .group_by(MonitoredPost.telegram_chat_id).subquery()
    )
    inquiries = (
        select(
            CandidateInquiry.telegram_user_id.label("chat_id"), func.count(CandidateInquiry.id).label("responses"),
            func.sum(case((CandidateInquiryAnalysis.relevant.is_(True), 1), else_=0)).label("relevant"),
        )
        .join(Candidate, Candidate.telegram_user_id == CandidateInquiry.telegram_user_id)
        .outerjoin(CandidateInquiryAnalysis)
        .where(Candidate.expires_at > now)
        .group_by(CandidateInquiry.telegram_user_id).subquery()
    )
    errors = (
        select(CoordinatorTask.chat_id, func.count(CoordinatorTaskActivity.error_category).label("errors"))
        .join(CoordinatorTaskActivity, CoordinatorTaskActivity.task_id == CoordinatorTask.id)
        .where(CoordinatorTask.chat_id.is_not(None))
        .group_by(CoordinatorTask.chat_id).subquery()
    )
    rows = await db.execute(
        select(TelegramChat, messages.c.messages, inquiries.c.responses, inquiries.c.relevant, errors.c.errors)
        .outerjoin(messages, messages.c.chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(inquiries, inquiries.c.chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(errors, errors.c.chat_id == TelegramChat.telegram_chat_id)
        .where(or_(TelegramChat.chat_type != "private", inquiries.c.responses.is_not(None)))
        .order_by(TelegramChat.title, TelegramChat.telegram_chat_id)
    )
    return [{
        "chat_id": chat.telegram_chat_id, "title": chat.title, "chat_type": chat.chat_type,
        "allowed_messages": total or 0, "voluntary_responses": responses or 0,
        "relevant_inquiries": relevant or 0, "errors": failed or 0,
    } for chat, total, responses, relevant, failed in rows]

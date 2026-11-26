from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator_service import account_coordinator
from models import Candidate, CandidateInquiry, PublicationPlan, TelegramAccount, TelegramAccountAvailability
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

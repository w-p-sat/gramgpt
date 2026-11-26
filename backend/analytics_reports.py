import csv
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from analytics_stats import inquiry_count, published_count
from models import CandidateInquiry, CandidateInquiryAnalysis, CandidateReplyDraft, CoordinatorTaskActivity, PublicationPlan
from work_hours import local_day_bounds


ReportPeriod = Literal["day", "week", "month"]
REPORT_COLUMNS = (
    ("start_date", "Початок"), ("end_date", "Кінець"), ("timezone", "Часовий пояс"),
    ("publications", "Публікації"), ("inquiries", "Вхідні звернення"), ("relevant", "Релевантні звернення"),
    ("with_reply", "Звернення з чернеткою відповіді"), ("conversion_percent", "Конверсія у чернетки, %"),
    ("completed", "Завершені завдання"), ("errors", "Помилки завдань"),
)


def report_dates(anchor: date, period: ReportPeriod) -> tuple[date, date]:
    if period == "week":
        first = anchor - timedelta(days=anchor.weekday())
        return first, first + timedelta(days=6)
    if period == "month":
        first = anchor.replace(day=1)
        next_month = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        return first, next_month - timedelta(days=1)
    return anchor, anchor


async def period_report(db: AsyncSession, zone: ZoneInfo, period: ReportPeriod, anchor: date | None) -> dict:
    now = datetime.now(timezone.utc)
    first, last = report_dates(anchor or now.astimezone(zone).date(), period)
    start, _ = local_day_bounds(first, zone)
    _, end = local_day_bounds(last, zone)
    received = (CandidateInquiry.received_at >= start, CandidateInquiry.received_at < end)
    relevant = select(CandidateInquiryAnalysis.inquiry_id).where(
        CandidateInquiryAnalysis.inquiry_id == CandidateInquiry.id, CandidateInquiryAnalysis.relevant.is_(True),
    ).exists()
    replied = select(CandidateReplyDraft.id).where(CandidateReplyDraft.inquiry_id == CandidateInquiry.id).exists()
    attempts = (CoordinatorTaskActivity.occurred_at >= start, CoordinatorTaskActivity.occurred_at < end)
    local_now = now.replace(tzinfo=None)
    counts = (await db.execute(select(
        published_count(PublicationPlan.finished_at >= start, PublicationPlan.finished_at < end),
        inquiry_count(local_now, *received), inquiry_count(local_now, *received, relevant), inquiry_count(local_now, *received, replied),
        select(func.count()).select_from(CoordinatorTaskActivity).where(*attempts, CoordinatorTaskActivity.status == "completed").scalar_subquery(),
        select(func.count(CoordinatorTaskActivity.error_category)).where(*attempts).scalar_subquery(),
    ))).one()
    published, inquiries, related, with_reply, completed, errors = counts
    return {
        "period": period, "start_date": first.isoformat(), "end_date": last.isoformat(), "timezone": zone.key,
        "publications": published, "inquiries": inquiries, "relevant": related, "with_reply": with_reply,
        "conversion_percent": round(100 * with_reply / inquiries, 2) if inquiries else None,
        "completed": completed, "errors": errors,
    }


def report_csv(data: dict) -> str:
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow([label for _, label in REPORT_COLUMNS])
    writer.writerow([data[key] for key, _ in REPORT_COLUMNS])
    return "\ufeff" + output.getvalue()

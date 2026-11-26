import re
import unicodedata

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import CandidateInquiry, CandidateInquiryAnalysis, Vacancy
from vacancy_api import utc_now


def words(value: str) -> tuple[str, ...]:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return tuple(re.findall(r"[^\W_]+", normalized))


async def latest_candidate_analysis(db: AsyncSession, user_id: int) -> CandidateInquiryAnalysis | None:
    return await db.scalar(
        select(CandidateInquiryAnalysis).join(CandidateInquiry)
        .where(CandidateInquiry.telegram_user_id == user_id)
        .order_by(CandidateInquiry.received_at.desc(), CandidateInquiry.id.desc()).limit(1)
    )


async def matching_vacancies(db: AsyncSession, occupation: str | None, country: str | None, limit: int) -> list[Vacancy]:
    if not occupation or not country:
        return []
    job_words = set(words(occupation))
    country_words = words(country)
    if not job_words or not country_words:
        return []
    rows = await db.stream_scalars(
        select(Vacancy).where(
            Vacancy.status == "verified", Vacancy.verified_at.is_not(None), Vacancy.valid_until >= utc_now().date(),
        ).order_by(Vacancy.verified_at.desc(), Vacancy.id.desc()).execution_options(yield_per=100)
    )
    matches = []
    try:
        async for vacancy in rows:
            if words(vacancy.country) == country_words and job_words.issubset(words(vacancy.title)):
                matches.append(vacancy)
                if len(matches) == limit:
                    break
    finally:
        await rows.close()
    return matches

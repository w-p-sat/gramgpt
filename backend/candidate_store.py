from datetime import datetime, timedelta
from ipaddress import ip_address

from fastapi import HTTPException, Request, Response
from sqlalchemy import delete, func, literal, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import Candidate, CandidateInquiry, TelegramSourcePermission
from vacancy_api import utc_now


CANDIDATE_RETENTION_DAYS = 90


async def local_candidate_access(request: Request, response: Response) -> None:
    try:
        local = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    if not local:
        raise HTTPException(status_code=403, detail="Дані кандидатів доступні лише локально")
    response.headers["Cache-Control"] = "no-store"


async def register_candidate(db: AsyncSession, user_id: int, confirmed_at: datetime) -> None:
    statement = insert(Candidate).values(
        telegram_user_id=user_id, status="new", created_at=confirmed_at,
        expires_at=confirmed_at + timedelta(days=CANDIDATE_RETENTION_DAYS),
    )
    await db.execute(statement.on_conflict_do_nothing(index_elements=[Candidate.telegram_user_id]))


async def initialize_candidates(db: AsyncSession) -> None:
    first_consent = func.min(CandidateInquiry.consent_confirmed_at)
    statement = insert(Candidate).from_select(
        ["telegram_user_id", "status", "created_at", "expires_at"],
        select(
            CandidateInquiry.telegram_user_id, literal("new"), first_consent,
            func.datetime(first_consent, f"+{CANDIDATE_RETENTION_DAYS} days"),
        ).group_by(CandidateInquiry.telegram_user_id),
    )
    await db.execute(statement.on_conflict_do_nothing(index_elements=[Candidate.telegram_user_id]))
    await prune_expired_candidates(db)


async def purge_candidate_data(db: AsyncSession, user_ids) -> None:
    await db.execute(update(TelegramSourcePermission).where(
        TelegramSourcePermission.operation == "candidate_inquiry",
        TelegramSourcePermission.telegram_chat_id.in_(user_ids),
    ).values(allowed=False))
    await db.execute(delete(CandidateInquiry).where(CandidateInquiry.telegram_user_id.in_(user_ids)))
    await db.execute(delete(Candidate).where(Candidate.telegram_user_id.in_(user_ids)))
    await db.commit()


async def prune_expired_candidates(db: AsyncSession) -> None:
    expired = select(Candidate.telegram_user_id).where(Candidate.expires_at <= utc_now())
    await purge_candidate_data(db, expired)

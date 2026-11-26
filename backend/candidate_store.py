from datetime import datetime, timedelta
from hashlib import sha256
from ipaddress import ip_address

from fastapi import HTTPException, Request, Response
from sqlalchemy import delete, func, literal, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import Candidate, CandidateInquiry, CandidateInquiryAnalysis, CandidateInquiryReceipt, CandidateReplyDraft, TelegramSourcePermission
from vacancy_api import utc_now


CANDIDATE_RETENTION_DAYS = 90


def inquiry_key(user_id: int, received_at: datetime, text: str) -> str:
    return sha256(f"{user_id}:{received_at.isoformat(timespec='microseconds')}:{text.strip()}".encode()).hexdigest()


def inquiry_by_receipt(account_id: int, user_id: int, message_id: int):
    return select(CandidateInquiry).join(CandidateInquiryReceipt).where(
        CandidateInquiryReceipt.account_id == account_id,
        CandidateInquiryReceipt.telegram_user_id == user_id,
        CandidateInquiryReceipt.telegram_message_id == message_id,
    )


async def record_inquiry_receipt(db: AsyncSession, account_id: int, user_id: int, message_id: int, inquiry_id: int) -> None:
    statement = insert(CandidateInquiryReceipt).values(
        account_id=account_id, telegram_user_id=user_id, telegram_message_id=message_id, inquiry_id=inquiry_id,
    )
    await db.execute(statement.on_conflict_do_nothing())


async def local_candidate_access(request: Request, response: Response) -> None:
    try:
        local = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    if not local:
        raise HTTPException(status_code=403, detail="Дані кандидатів доступні лише локально")
    response.headers["Cache-Control"] = "no-store"


async def require_candidate(db: AsyncSession, candidate_id: int) -> Candidate:
    row = await db.get(Candidate, candidate_id) if 0 < candidate_id < 2**63 else None
    if row is None or row.expires_at <= utc_now():
        raise HTTPException(status_code=404, detail="Кандидата не знайдено")
    return row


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
    old_rows = await db.scalars(select(CandidateInquiry).where(CandidateInquiry.inquiry_key.is_(None)).order_by(CandidateInquiry.id))
    for row in old_rows:
        key = inquiry_key(row.telegram_user_id, row.received_at, row.text)
        canonical = await db.scalar(select(CandidateInquiry.id).where(CandidateInquiry.inquiry_key == key))
        if canonical is None:
            row.inquiry_key = key
            canonical = row.id
        if row.account_id is not None:
            await record_inquiry_receipt(db, row.account_id, row.telegram_user_id, row.telegram_message_id, canonical)
        if row.id != canonical:
            await db.delete(row)
    await db.commit()


async def purge_candidate_data(db: AsyncSession, user_ids) -> None:
    await db.execute(update(TelegramSourcePermission).where(
        TelegramSourcePermission.operation == "candidate_inquiry",
        TelegramSourcePermission.telegram_chat_id.in_(user_ids),
    ).values(allowed=False))
    inquiry_ids = select(CandidateInquiry.id).where(CandidateInquiry.telegram_user_id.in_(user_ids))
    await db.execute(delete(CandidateReplyDraft).where(CandidateReplyDraft.inquiry_id.in_(inquiry_ids)))
    await db.execute(delete(CandidateInquiryAnalysis).where(CandidateInquiryAnalysis.inquiry_id.in_(inquiry_ids)))
    await db.execute(delete(CandidateInquiryReceipt).where(CandidateInquiryReceipt.telegram_user_id.in_(user_ids)))
    await db.execute(delete(CandidateInquiry).where(CandidateInquiry.telegram_user_id.in_(user_ids)))
    await db.execute(delete(Candidate).where(Candidate.telegram_user_id.in_(user_ids)))
    await db.commit()


async def prune_expired_candidates(db: AsyncSession) -> None:
    expired = select(Candidate.telegram_user_id).where(Candidate.expires_at <= utc_now())
    await purge_candidate_data(db, expired)

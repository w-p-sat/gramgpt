import asyncio
import re
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool
from sqlalchemy import literal, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_service import MODEL, GeminiError, classify_job_request
from candidate_matching import matching_vacancies
from candidate_store import ACTIVE_DIALOG_STATES, local_candidate_access, prune_expired_candidates
from gemini_metrics import record_gemini_usage
from models import Candidate, CandidateInquiry, CandidateInquiryAnalysis, TelegramSourcePermission
from vacancy_api import utc_now


CONTACT_PATTERNS = (
    re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}"),
    re.compile(r"(?<!\w)(?:\+\d[\d\s().-]{6,}\d|\d[\d(). -]{6,}\d)(?!\w)"),
    re.compile(r"(?<!\w)@[A-Za-z0-9_]{3,}"),
)


class CandidateAnalysisRequest(BaseModel):
    consent_confirmed: StrictBool = False


class CandidateAnalysisView(BaseModel):
    inquiry_id: int
    occupation: str | None
    country: str | None
    intends_employment: bool
    relevant: bool
    confidence: float
    analyzed_at: datetime

    @classmethod
    def from_record(cls, row: CandidateInquiryAnalysis) -> "CandidateAnalysisView":
        return cls(
            inquiry_id=row.inquiry_id, occupation=row.occupation, country=row.country,
            intends_employment=row.intends_employment, relevant=row.relevant, confidence=row.confidence,
            analyzed_at=row.analyzed_at.replace(tzinfo=timezone.utc),
        )


def analysis_access(inquiry_id: int, now: datetime):
    def permitted(operation: str):
        return select(TelegramSourcePermission.telegram_chat_id).where(
            TelegramSourcePermission.telegram_chat_id == CandidateInquiry.telegram_user_id,
            TelegramSourcePermission.operation == operation,
            TelegramSourcePermission.allowed.is_(True),
        ).correlate(CandidateInquiry).exists()

    return (
        select(CandidateInquiry)
        .join(Candidate, Candidate.telegram_user_id == CandidateInquiry.telegram_user_id)
        .where(
            CandidateInquiry.id == inquiry_id, Candidate.expires_at > now, Candidate.status.in_(ACTIVE_DIALOG_STATES),
            permitted("candidate_inquiry"), permitted("ai_analysis"),
        )
    )


def candidate_analysis_router(get_db) -> APIRouter:
    router = APIRouter(prefix="/api/candidate-inquiries", tags=["candidate analysis"], dependencies=[Depends(local_candidate_access)])
    DB = Annotated[AsyncSession, Depends(get_db)]
    analysis_lock = asyncio.Lock()

    @router.get("/{inquiry_id}/analysis")
    async def get_analysis(inquiry_id: int, db: DB) -> CandidateAnalysisView | None:
        await prune_expired_candidates(db)
        if not 0 < inquiry_id < 2**63:
            raise HTTPException(status_code=404, detail="Звернення не знайдено")
        row = await db.get(CandidateInquiryAnalysis, inquiry_id)
        return CandidateAnalysisView.from_record(row) if row is not None else None

    @router.post("/{inquiry_id}/analysis")
    async def analyze_inquiry(inquiry_id: int, data: CandidateAnalysisRequest, db: DB) -> CandidateAnalysisView:
        if not 0 < inquiry_id < 2**63:
            raise HTTPException(status_code=404, detail="Звернення не знайдено")
        if not data.consent_confirmed:
            raise HTTPException(status_code=409, detail="Підтвердьте згоду кандидата на AI-аналіз")
        async with analysis_lock:
            await prune_expired_candidates(db)
            inquiry = await db.scalar(analysis_access(inquiry_id, utc_now()))
            if inquiry is None:
                raise HTTPException(status_code=409, detail="Звернення недоступне або немає дозволу на AI-аналіз")
            saved = await db.get(CandidateInquiryAnalysis, inquiry_id)
            if saved is not None:
                record_gemini_usage(MODEL, cache_hits=1)
                return CandidateAnalysisView.from_record(saved)
            text = inquiry.text
            for pattern in CONTACT_PATTERNS:
                text = pattern.sub("[контакт]", text)
            await db.rollback()
            try:
                async with asyncio.timeout(20):
                    result = await asyncio.to_thread(classify_job_request, text, timeout_ms=15000)
            except GeminiError as error:
                raise HTTPException(status_code=error.status_code, detail=str(error)) from None
            except TimeoutError:
                raise HTTPException(status_code=504, detail="Час очікування Gemini вичерпано") from None

            occupation = result.occupation if result.is_job_seeker else None
            country = result.country if result.is_job_seeker else None
            relevant = bool(await matching_vacancies(db, occupation, country, limit=1))
            now = utc_now()
            source = analysis_access(inquiry_id, now).with_only_columns(
                CandidateInquiry.id, literal(occupation), literal(country), literal(result.is_job_seeker),
                literal(relevant), literal(result.confidence), literal(now),
            )
            statement = insert(CandidateInquiryAnalysis).from_select(
                ["inquiry_id", "occupation", "country", "intends_employment", "relevant", "confidence", "analyzed_at"], source,
            )
            row = await db.scalar(statement.on_conflict_do_nothing().returning(CandidateInquiryAnalysis))
            if row is None:
                row = await db.get(CandidateInquiryAnalysis, inquiry_id)
            if row is None:
                raise HTTPException(status_code=409, detail="Згода або доступ до звернення змінилися")
            await db.commit()
            return CandidateAnalysisView.from_record(row)

    return router

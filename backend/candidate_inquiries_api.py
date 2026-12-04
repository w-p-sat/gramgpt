import asyncio
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import and_, func, literal, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from automation_control import account_restricted, emergency_latched
from candidate_analysis_api import CandidateAnalysisView
from chat_sync_service import SourcePermissionUpdate, set_source_permission
from candidate_matching import latest_candidate_analysis, matching_vacancies
from candidate_store import (
    ACTIVE_DIALOG_STATES, INBOUND_PRIVACY_SIGNALS, CandidateStatus, DialogAction, inquiry_by_receipt, inquiry_key, local_candidate_access,
    prune_expired_candidates, purge_candidate_data, record_inquiry_receipt, register_candidate, require_candidate, transition_dialog,
)
from models import (
    Candidate, CandidateDialogEvent, CandidateInquiry, CandidateInquiryAnalysis,
    TelegramAccount, TelegramAccountAvailability, TelegramAccountChat,
    TelegramChat, TelegramSourcePermission,
)
from telegram_service import DialogSyncError, read_inbound_inquiry
from vacancy_api import VacancyView, utc_now


class InquiryInput(BaseModel):
    account_id: int = Field(gt=0, lt=2**63, strict=True)
    telegram_user_id: int = Field(gt=0, lt=2**63, strict=True)
    telegram_message_id: int = Field(gt=0, lt=2**31, strict=True)
    consent_confirmed: StrictBool = False


class InquiryView(BaseModel):
    id: int
    account_id: int | None
    telegram_user_id: int
    telegram_message_id: int
    received_at: datetime
    consent_confirmed_at: datetime

    @classmethod
    def from_record(cls, row: CandidateInquiry) -> "InquiryView":
        return cls(
            id=row.id, account_id=row.account_id, telegram_user_id=row.telegram_user_id,
            telegram_message_id=row.telegram_message_id, received_at=row.received_at.replace(tzinfo=timezone.utc),
            consent_confirmed_at=row.consent_confirmed_at.replace(tzinfo=timezone.utc),
        )


class InquirySource(BaseModel):
    telegram_user_id: int
    title: str
    allowed: bool
    ai_allowed: bool


class CandidateView(BaseModel):
    id: int
    status: str
    inquiry_count: int
    created_at: datetime
    expires_at: datetime

    @classmethod
    def from_record(cls, row: Candidate, count: int) -> "CandidateView":
        return cls(
            id=row.id, status=row.status, inquiry_count=count,
            created_at=row.created_at.replace(tzinfo=timezone.utc), expires_at=row.expires_at.replace(tzinfo=timezone.utc),
        )


class CandidateMatches(BaseModel):
    inquiry_id: int | None = None
    occupation: str | None = None
    country: str | None = None
    vacancies: list[VacancyView] = Field(default_factory=list)


class DialogTransition(BaseModel):
    action: DialogAction


class DialogEventView(BaseModel):
    previous_status: str
    status: str
    origin: str
    occurred_at: datetime


class DialogView(BaseModel):
    status: str
    events: list[DialogEventView]


class InquiryHistoryItem(InquiryView):
    text: str | None
    analysis: CandidateAnalysisView | None


class CandidateExportRequest(BaseModel):
    candidate_ids: list[Annotated[int, Field(gt=0, lt=2**63, strict=True)]] = Field(min_length=1, max_length=100)
    include_preferences: StrictBool = False
    confirm: StrictBool = False


def candidate_inquiry_count():
    return select(func.count()).select_from(CandidateInquiry).where(
        CandidateInquiry.telegram_user_id == Candidate.telegram_user_id,
    ).scalar_subquery()


def inquiry_access(account_id: int, user_id: int):
    return (
        select(TelegramAccount.phone)
        .join(TelegramAccountChat, TelegramAccountChat.account_id == TelegramAccount.id)
        .join(TelegramChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id)
        .join(TelegramSourcePermission, TelegramSourcePermission.telegram_chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(TelegramAccountAvailability, TelegramAccountAvailability.account_id == TelegramAccount.id)
        .where(
            TelegramAccount.id == account_id, TelegramAccount.enabled.is_(True),
            TelegramAccount.status == "connected",
            ~account_restricted(TelegramAccount.id, datetime.now(timezone.utc).replace(tzinfo=None)),
            or_(TelegramAccountAvailability.account_id.is_(None), TelegramAccountAvailability.state == "available"),
            TelegramChat.telegram_chat_id == user_id, TelegramChat.chat_type == "private",
            TelegramAccountChat.active.is_(True), TelegramAccountChat.rights["can_read"].as_boolean().is_(True),
            TelegramSourcePermission.operation == "candidate_inquiry", TelegramSourcePermission.allowed.is_(True),
            ~select(Candidate.id).where(
                Candidate.telegram_user_id == user_id, Candidate.status.in_(("opted_out", "deletion_requested")),
            ).exists(),
        )
    )


def candidate_inquiries_router(get_db) -> APIRouter:
    router = APIRouter(prefix="/api", tags=["candidate inquiries"], dependencies=[Depends(local_candidate_access)])
    DB = Annotated[AsyncSession, Depends(get_db)]

    @router.get("/candidate-inquiry-sources")
    async def list_inquiry_sources(
        db: DB, limit: int = Query(default=100, ge=1, le=200), offset: int = Query(default=0, ge=0),
    ) -> list[InquirySource]:
        await prune_expired_candidates(db)
        ai_permission = aliased(TelegramSourcePermission)
        rows = await db.execute(
            select(TelegramChat.telegram_chat_id, TelegramChat.title, TelegramSourcePermission.allowed, ai_permission.allowed)
            .outerjoin(TelegramSourcePermission, and_(
                TelegramSourcePermission.telegram_chat_id == TelegramChat.telegram_chat_id,
                TelegramSourcePermission.operation == "candidate_inquiry",
            ))
            .outerjoin(ai_permission, and_(
                ai_permission.telegram_chat_id == TelegramChat.telegram_chat_id,
                ai_permission.operation == "ai_analysis",
            ))
            .where(TelegramChat.chat_type == "private")
            .order_by(TelegramChat.title, TelegramChat.telegram_chat_id).limit(limit).offset(offset)
        )
        return [
            InquirySource(telegram_user_id=chat_id, title=title, allowed=bool(allowed), ai_allowed=bool(ai_allowed))
            for chat_id, title, allowed, ai_allowed in rows
        ]

    @router.put("/candidate-inquiry-sources/{user_id}")
    async def update_inquiry_source(user_id: int, data: SourcePermissionUpdate, db: DB) -> SourcePermissionUpdate:
        if not 0 < user_id < 2**63 or not await set_source_permission(db, user_id, "candidate_inquiry", data.allowed):
            raise HTTPException(status_code=404, detail="Приватний чат не знайдено")
        return data

    @router.get("/candidate-inquiries")
    async def list_inquiries(db: DB, limit: int = Query(default=100, ge=1, le=200)) -> list[InquiryView]:
        await prune_expired_candidates(db)
        rows = await db.scalars(select(CandidateInquiry).order_by(
            CandidateInquiry.received_at.desc(), CandidateInquiry.id.desc(),
        ).limit(limit))
        return [InquiryView.from_record(row) for row in rows]

    @router.post("/candidate-inquiries", status_code=201)
    async def register_inquiry(data: InquiryInput, db: DB) -> InquiryView:
        if not data.consent_confirmed:
            raise HTTPException(status_code=409, detail="Підтвердьте добровільне звернення кандидата")
        await prune_expired_candidates(db)
        if await db.scalar(select(emergency_latched())):
            raise HTTPException(status_code=409, detail="Активна аварійна зупинка")
        access = inquiry_access(data.account_id, data.telegram_user_id)
        phone = await db.scalar(access)
        if phone is None:
            raise HTTPException(status_code=409, detail="Потрібні дозвіл джерела та доступ підключеного акаунта")
        receipt = inquiry_by_receipt(data.account_id, data.telegram_user_id, data.telegram_message_id)
        existing = await db.scalar(receipt)
        if existing is not None:
            return InquiryView.from_record(existing)
        await db.rollback()
        try:
            async with asyncio.timeout(20):
                message = await read_inbound_inquiry(phone, data.telegram_user_id, data.telegram_message_id)
        except ValueError:
            raise HTTPException(status_code=409, detail="Потрібне пряме вхідне повідомлення кандидата") from None
        except DialogSyncError as error:
            if error.category == "rate_limit":
                raise HTTPException(
                    status_code=429, detail="Обмеження Telegram",
                    headers={"Retry-After": str(error.retry_after or 1)},
                ) from None
            status = 409 if error.category == "unauthorized" else 503
            raise HTTPException(status_code=status, detail="Не вдалося підтвердити доступ до звернення") from None
        except Exception:
            raise HTTPException(status_code=503, detail="Не вдалося прочитати повідомлення") from None
        key = inquiry_key(data.telegram_user_id, message.received_at, message.text)
        current_access = access.where(TelegramAccount.phone == phone, ~emergency_latched()).exists()
        statement = insert(CandidateInquiry).from_select(
            ["account_id", "telegram_user_id", "telegram_message_id", "inquiry_key", "text", "received_at", "consent_confirmed_at"],
            select(
                literal(data.account_id), literal(data.telegram_user_id), literal(data.telegram_message_id),
                literal(key), literal(message.text), literal(message.received_at), literal(utc_now()),
            ).where(current_access),
        )
        row = await db.scalar(statement.on_conflict_do_nothing().returning(CandidateInquiry))
        if row is None:
            row = await db.scalar(receipt.where(current_access))
        if row is None:
            row = await db.scalar(select(CandidateInquiry).where(CandidateInquiry.inquiry_key == key, current_access))
        if row is None:
            raise HTTPException(status_code=409, detail="Доступ до звернення змінився")
        await register_candidate(db, row.telegram_user_id, row.consent_confirmed_at)
        await record_inquiry_receipt(db, data.account_id, data.telegram_user_id, data.telegram_message_id, row.id)
        signal = INBOUND_PRIVACY_SIGNALS.get(row.text.strip().casefold())
        if signal:
            candidate = await db.scalar(select(Candidate).where(Candidate.telegram_user_id == row.telegram_user_id))
            await transition_dialog(db, candidate, signal, "inbound")
        await db.commit()
        return InquiryView.from_record(row)

    @router.get("/candidates")
    async def list_candidates(
        db: DB, status: CandidateStatus | None = None, limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[CandidateView]:
        await prune_expired_candidates(db)
        statement = select(Candidate, candidate_inquiry_count()).order_by(Candidate.id.desc()).limit(limit).offset(offset)
        if status is not None:
            statement = statement.where(Candidate.status == status)
        return [CandidateView.from_record(row, total) for row, total in await db.execute(statement)]

    @router.post("/candidates/export")
    async def export_candidates(data: CandidateExportRequest, db: DB) -> JSONResponse:
        if not data.confirm:
            raise HTTPException(status_code=409, detail="Підтвердьте експорт вибраних карток")
        await prune_expired_candidates(db)
        ids = set(data.candidate_ids)
        rows = (await db.execute(select(Candidate, candidate_inquiry_count()).where(
            Candidate.id.in_(ids), Candidate.status.not_in(("opted_out", "deletion_requested")),
        ).order_by(Candidate.id))).all()
        if len(rows) != len(ids):
            raise HTTPException(status_code=409, detail="Деякі вибрані картки недоступні для експорту")
        records = []
        for candidate, total in rows:
            record = CandidateView.from_record(candidate, total).model_dump(mode="json")
            if data.include_preferences:
                analysis = await latest_candidate_analysis(db, candidate.telegram_user_id)
                if analysis is not None:
                    record["preferences"] = {
                        "occupation": analysis.occupation, "country": analysis.country,
                        "intends_employment": analysis.intends_employment, "confidence": analysis.confidence,
                    }
            records.append(record)
        return JSONResponse(
            {"candidates": records}, headers={
                "Cache-Control": "no-store", "Content-Disposition": 'attachment; filename="gramgpt-candidates.json"',
            },
        )

    @router.get("/candidates/{candidate_id}/history")
    async def candidate_history(
        candidate_id: int, db: DB, include_text: bool = False, limit: int = Query(default=100, ge=1, le=200),
    ) -> list[InquiryHistoryItem]:
        await prune_expired_candidates(db)
        candidate = await require_candidate(db, candidate_id)
        allow_text = include_text and candidate.status not in ("opted_out", "deletion_requested")
        rows = await db.execute(select(CandidateInquiry, CandidateInquiryAnalysis).outerjoin(CandidateInquiryAnalysis).where(
            CandidateInquiry.telegram_user_id == candidate.telegram_user_id,
        ).order_by(CandidateInquiry.received_at.desc(), CandidateInquiry.id.desc()).limit(limit))
        return [
            InquiryHistoryItem(
                **InquiryView.from_record(inquiry).model_dump(), text=inquiry.text if allow_text else None,
                analysis=CandidateAnalysisView.from_record(analysis) if analysis is not None else None,
            )
            for inquiry, analysis in rows
        ]

    @router.delete("/candidates/{candidate_id}", status_code=204)
    async def delete_candidate(candidate_id: int, db: DB) -> Response:
        await prune_expired_candidates(db)
        row = await require_candidate(db, candidate_id)
        await purge_candidate_data(db, [row.telegram_user_id])
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @router.get("/candidates/{candidate_id}/matches")
    async def get_candidate_matches(
        candidate_id: int, db: DB, limit: int = Query(default=20, ge=1, le=100),
    ) -> CandidateMatches:
        await prune_expired_candidates(db)
        candidate = await require_candidate(db, candidate_id)
        analysis = await latest_candidate_analysis(db, candidate.telegram_user_id)
        if analysis is None or candidate.status not in ACTIVE_DIALOG_STATES:
            return CandidateMatches()
        matched = (
            await matching_vacancies(db, analysis.occupation, analysis.country, limit)
            if analysis.intends_employment else []
        )
        return CandidateMatches(
            inquiry_id=analysis.inquiry_id, occupation=analysis.occupation, country=analysis.country,
            vacancies=[VacancyView.from_record(vacancy) for vacancy in matched],
        )

    @router.get("/candidates/{candidate_id}/dialog")
    async def get_dialog(candidate_id: int, db: DB) -> DialogView:
        await prune_expired_candidates(db)
        candidate = await require_candidate(db, candidate_id)
        events = await db.scalars(select(CandidateDialogEvent).where(
            CandidateDialogEvent.candidate_id == candidate_id,
        ).order_by(CandidateDialogEvent.id.desc()).limit(100))
        return DialogView(status=candidate.status, events=[
            DialogEventView(previous_status=row.previous_status, status=row.status, origin=row.origin,
                            occurred_at=row.occurred_at.replace(tzinfo=timezone.utc))
            for row in events
        ])

    @router.post("/candidates/{candidate_id}/dialog")
    async def update_dialog(candidate_id: int, data: DialogTransition, db: DB) -> DialogView:
        await prune_expired_candidates(db)
        candidate = await require_candidate(db, candidate_id)
        await transition_dialog(db, candidate, data.action, "operator")
        await db.commit()
        return await get_dialog(candidate_id, db)

    return router

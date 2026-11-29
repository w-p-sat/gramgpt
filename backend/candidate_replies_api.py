import asyncio
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import literal, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_service import GeminiError, generate_candidate_reply_style
from candidate_analysis_api import analysis_access
from candidate_matching import matching_vacancies, preference_match
from candidate_store import ACTIVE_DIALOG_STATES, local_candidate_access, prune_expired_candidates, require_candidate
from mailing_models import MailingDialoguePreset, MailingProfile
from mailing_service import get_options
from models import Candidate, CandidateInquiry, CandidateInquiryAnalysis, CandidateReplyDraft, TelegramSourcePermission, Vacancy
from vacancy_api import is_current_vacancy, require_vacancy, utc_now


RECRUITING_INTRO = "Вітаю! На зв’язку рекрутинговий сервіс GramGPT."


class ReplyDraftRequest(BaseModel):
    inquiry_id: int = Field(gt=0, lt=2**63, strict=True)
    vacancy_id: int | None = Field(default=None, gt=0, lt=2**63, strict=True)
    mailing_profile_id: int | None = Field(default=None, gt=0, lt=2**63, strict=True)
    consent_confirmed: bool = Field(default=False, strict=True)


REPLY_OPENINGS = {
    "standard": RECRUITING_INTRO,
    "brief": "Вітаю! Це рекрутинговий сервіс GramGPT.",
    "supportive": "Вітаю! Рекрутинговий сервіс GramGPT дякує за ваше звернення.",
}


class ReplyDraftView(BaseModel):
    id: int
    inquiry_id: int
    vacancy_id: int | None
    kind: Literal["vacancy", "no_match", "clarification", "acknowledgement"]
    text: str
    current: bool
    created_at: datetime

    @classmethod
    def from_record(cls, row: CandidateReplyDraft, current: bool) -> "ReplyDraftView":
        return cls(
            id=row.id, inquiry_id=row.inquiry_id, vacancy_id=row.vacancy_id,
            kind=row.kind, text=row.text, current=current, created_at=row.created_at.replace(tzinfo=timezone.utc),
        )


def vacancy_reply(vacancy: Vacancy) -> str:
    location = ", ".join(part for part in (vacancy.city, vacancy.country) if part)
    lines = [f"Перевірена вакансія — {vacancy.title}.", f"Місце роботи — {location}.", vacancy.description]
    if vacancy.salary is not None:
        lines.append(f"Зарплата — {vacancy.salary}.")
    if vacancy.terms:
        lines.append(vacancy.terms)
    lines.append(f"Інформація актуальна до {vacancy.valid_until.isoformat()}.")
    return "\n".join(lines)


def candidate_replies_router(get_db) -> APIRouter:
    router = APIRouter(prefix="/api/candidates", tags=["candidate replies"], dependencies=[Depends(local_candidate_access)])
    DB = Annotated[AsyncSession, Depends(get_db)]

    @router.get("/{candidate_id}/reply-drafts")
    async def list_reply_drafts(
        candidate_id: int, db: DB, limit: int = Query(default=50, ge=1, le=200),
    ) -> list[ReplyDraftView]:
        await prune_expired_candidates(db)
        candidate = await require_candidate(db, candidate_id)
        permission = await db.get(TelegramSourcePermission, (candidate.telegram_user_id, "candidate_inquiry"))
        active = candidate.status in ACTIVE_DIALOG_STATES and permission is not None and permission.allowed
        rows = await db.execute(
            select(CandidateReplyDraft, Vacancy).outerjoin(Vacancy)
            .where(CandidateReplyDraft.candidate_id == candidate_id)
            .order_by(CandidateReplyDraft.id.desc()).limit(limit)
        )
        return [
            ReplyDraftView.from_record(
                row, active and (
                    row.vacancy_id is None or
                    (vacancy is not None and vacancy.updated_at == row.vacancy_updated_at and is_current_vacancy(vacancy))
                ),
            )
            for row, vacancy in rows
        ]

    @router.post("/{candidate_id}/reply-drafts", status_code=201)
    async def create_reply_draft(candidate_id: int, data: ReplyDraftRequest, db: DB) -> ReplyDraftView:
        await prune_expired_candidates(db)
        candidate = await require_candidate(db, candidate_id)
        if candidate.status not in ACTIVE_DIALOG_STATES:
            raise HTTPException(status_code=409, detail="Діалог призупинено")
        inquiry = await db.get(CandidateInquiry, data.inquiry_id)
        if inquiry is None or inquiry.telegram_user_id != candidate.telegram_user_id:
            raise HTTPException(status_code=404, detail="Звернення не знайдено")
        mailing = await db.get(MailingProfile, data.mailing_profile_id) if data.mailing_profile_id else None
        if data.mailing_profile_id and (mailing is None or mailing.archived_at is not None):
            raise HTTPException(status_code=404, detail="Профіль розсилки не знайдено")
        dialogue = get_options(mailing).dialogue if mailing else None
        if dialogue and dialogue.mode == "off":
            raise HTTPException(status_code=409, detail="Нейродіалоги профілю вимкнено")
        allowed_ai = bool(dialogue and dialogue.mode == "ai")
        if allowed_ai and (not data.consent_confirmed or not await db.scalar(analysis_access(inquiry.id, utc_now()))):
            raise HTTPException(status_code=409, detail="Потрібні згода кандидата й дозвіл на AI")
        analysis = await db.get(CandidateInquiryAnalysis, inquiry.id)
        vacancy = None
        if data.vacancy_id is not None:
            vacancy = await require_vacancy(db, data.vacancy_id)
            if not (
                analysis is not None and analysis.intends_employment and is_current_vacancy(vacancy)
                and preference_match(vacancy, analysis.occupation, analysis.country)
            ):
                raise HTTPException(status_code=409, detail="Виберіть актуальну вакансію, що відповідає зверненню")
            kind, body = "vacancy", vacancy_reply(vacancy)
        elif dialogue and dialogue.mode == "text":
            kind, body = "acknowledgement", dialogue.text
        elif analysis is None or (analysis.intends_employment and (not analysis.occupation or not analysis.country)):
            kind, body = "clarification", "Уточніть, будь ласка, бажану професію та країну працевлаштування."
        elif not analysis.intends_employment:
            kind, body = "acknowledgement", "Дякуємо за звернення."
        else:
            if await matching_vacancies(db, analysis.occupation, analysis.country, limit=1):
                raise HTTPException(status_code=409, detail="Виберіть одну з актуальних вакансій")
            kind, body = "no_match", "Зараз у каталозі немає перевіреної вакансії за вказаними критеріями."

        opening = RECRUITING_INTRO
        if dialogue and dialogue.mode == "text" and vacancy is not None:
            body = f"{dialogue.text}\n\n{body}"
        mailing_revision = mailing.revision if mailing else None
        vacancy_version = vacancy.updated_at if vacancy else None
        custom_version = None
        if allowed_ai:
            preset, instruction = dialogue.preset, dialogue.instruction
            if dialogue.custom_preset_id is not None:
                custom = await db.get(MailingDialoguePreset, dialogue.custom_preset_id)
                if custom is None or custom.archived_at is not None:
                    raise HTTPException(status_code=409, detail="Користувацький AI-пресет недоступний")
                custom_version = custom.updated_at
                preset = custom.base_preset
                instruction = f"{custom.instruction}\n{instruction}".strip()
            await db.rollback()
            try:
                async with asyncio.timeout(20):
                    style = await asyncio.to_thread(generate_candidate_reply_style, preset, kind, instruction)
            except GeminiError as error:
                raise HTTPException(status_code=error.status_code, detail=str(error)) from None
            except TimeoutError:
                raise HTTPException(status_code=504, detail="Час очікування Gemini вичерпано") from None
            opening = REPLY_OPENINGS[style]
        now = utc_now()
        allowed = select(TelegramSourcePermission.telegram_chat_id).where(
            TelegramSourcePermission.telegram_chat_id == Candidate.telegram_user_id,
            TelegramSourcePermission.operation == "candidate_inquiry", TelegramSourcePermission.allowed.is_(True),
        ).correlate(Candidate).exists()
        eligible = select(
            Candidate.id, CandidateInquiry.id, literal(data.vacancy_id),
            literal(vacancy_version), literal(kind), literal(f"{opening}\n\n{body}"), literal(now),
        ).select_from(Candidate).join(CandidateInquiry, CandidateInquiry.telegram_user_id == Candidate.telegram_user_id).where(
            Candidate.id == candidate_id, Candidate.status.in_(ACTIVE_DIALOG_STATES), Candidate.expires_at > now,
            CandidateInquiry.id == data.inquiry_id, allowed,
        )
        if vacancy is not None:
            eligible = eligible.where(select(Vacancy.id).where(
                Vacancy.id == data.vacancy_id, Vacancy.updated_at == vacancy_version,
                Vacancy.status == "verified", Vacancy.valid_until >= now.date(),
            ).exists())
        if mailing_revision is not None:
            eligible = eligible.where(select(MailingProfile.id).where(
                MailingProfile.id == data.mailing_profile_id, MailingProfile.revision == mailing_revision,
                MailingProfile.archived_at.is_(None),
            ).exists())
        if allowed_ai:
            eligible = eligible.where(analysis_access(data.inquiry_id, now).correlate(None).exists())
        if custom_version is not None:
            eligible = eligible.where(select(MailingDialoguePreset.id).where(
                MailingDialoguePreset.id == dialogue.custom_preset_id, MailingDialoguePreset.archived_at.is_(None),
                MailingDialoguePreset.updated_at == custom_version,
            ).exists())
        statement = insert(CandidateReplyDraft).from_select(
            ["candidate_id", "inquiry_id", "vacancy_id", "vacancy_updated_at", "kind", "text", "created_at"], eligible,
        )
        draft = await db.scalar(statement.returning(CandidateReplyDraft))
        if draft is None:
            raise HTTPException(status_code=409, detail="Звернення, згода або актуальність вакансії змінилися")
        await db.commit()
        return ReplyDraftView.from_record(draft, current=True)

    return router

import asyncio
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import literal, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_service import GeminiError, generate_vacancy_outline
from models import PublicationDraft, PublicationTemplate, Vacancy
from publication_templates_api import render_template
from vacancy_api import is_current_vacancy, require_vacancy, utc_now


class DraftRequest(BaseModel):
    vacancy_id: int = Field(gt=0, lt=2**63)
    template_id: int | None = Field(default=None, gt=0, lt=2**63)


class DraftView(BaseModel):
    id: int
    vacancy_id: int
    template_id: int | None
    text: str
    created_at: datetime
    current: bool

    @classmethod
    def from_record(cls, row: PublicationDraft, *, current: bool) -> "DraftView":
        return cls(
            id=row.id, vacancy_id=row.vacancy_id, template_id=row.template_id, text=row.text,
            created_at=row.created_at.replace(tzinfo=timezone.utc), current=current,
        )


def announcement_sections(vacancy: Vacancy) -> dict[str, str]:
    location = ", ".join(place for place in (vacancy.city, vacancy.country) if place)
    sections = {
        "location": f"Місце роботи — {location}",
        "description": vacancy.description,
        "valid_until": f"Актуальна до {vacancy.valid_until.isoformat()}",
    }
    if vacancy.salary is not None:
        sections["salary"] = f"Зарплата — {vacancy.salary}"
    if vacancy.terms is not None:
        sections["terms"] = vacancy.terms
    return sections


def publication_drafts_router(get_db) -> APIRouter:
    router = APIRouter(prefix="/api/publication-drafts", tags=["publication drafts"])
    DB = Annotated[AsyncSession, Depends(get_db)]

    @router.get("")
    async def list_drafts(
        db: DB, vacancy_id: int | None = Query(default=None, gt=0, lt=2**63),
        limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
    ) -> list[DraftView]:
        statement = select(PublicationDraft, Vacancy).join(Vacancy).order_by(PublicationDraft.id.desc()).limit(limit).offset(offset)
        if vacancy_id is not None:
            statement = statement.where(PublicationDraft.vacancy_id == vacancy_id)
        return [
            DraftView.from_record(draft, current=draft.vacancy_updated_at == vacancy.updated_at and is_current_vacancy(vacancy))
            for draft, vacancy in await db.execute(statement)
        ]

    @router.post("", status_code=201)
    async def create_draft(data: DraftRequest, db: DB) -> DraftView:
        vacancy = await require_vacancy(db, data.vacancy_id)
        if not is_current_vacancy(vacancy):
            raise HTTPException(status_code=409, detail="Потрібна актуальна перевірена вакансія")
        version = vacancy.updated_at
        if data.template_id is not None:
            template = await db.get(PublicationTemplate, data.template_id)
            if template is None:
                raise HTTPException(status_code=404, detail="Шаблон не знайдено")
            text = render_template(template.body, vacancy)
        else:
            title = vacancy.title
            sections = announcement_sections(vacancy)
            await db.rollback()
            try:
                async with asyncio.timeout(20):
                    outline = await asyncio.to_thread(generate_vacancy_outline, title, sections)
            except GeminiError as error:
                raise HTTPException(status_code=error.status_code, detail=str(error)) from None
            except TimeoutError:
                raise HTTPException(status_code=504, detail="Час очікування Gemini вичерпано") from None
            heading = title if outline.heading == "title" else f"Вакансія — {title}"
            text = "\n\n".join([heading, *(sections[key] for key in outline.sections)])
        now = utc_now()
        statement = insert(PublicationDraft).from_select(
            ["vacancy_id", "vacancy_updated_at", "template_id", "text", "created_at"],
            select(Vacancy.id, Vacancy.updated_at, literal(data.template_id), literal(text), literal(now)).where(
                Vacancy.id == data.vacancy_id, Vacancy.updated_at == version, Vacancy.status == "verified",
                Vacancy.verified_at.is_not(None), Vacancy.valid_until >= now.date(),
            ),
        )
        draft = await db.scalar(statement.returning(PublicationDraft))
        if draft is None:
            raise HTTPException(status_code=409, detail="Вакансію змінено. Перевірте її та створіть нову чернетку")
        await db.commit()
        return DraftView.from_record(draft, current=True)

    return router

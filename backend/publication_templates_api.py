from datetime import datetime, timezone
from string import Formatter
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models import PublicationTemplate, Vacancy
from vacancy_api import VacancyInput, require_vacancy, utc_now
from mailing_library import library_template_condition


def referenced_fields(body: str) -> set[str]:
    fields = set()
    for _, name, spec, conversion in Formatter().parse(body):
        if name is None:
            continue
        if name not in VacancyInput.model_fields or spec or conversion:
            raise ValueError("Template contains an unsupported vacancy field")
        fields.add(name)
    return fields


class TemplateInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=6000)

    @field_validator("body")
    @classmethod
    def validate_placeholders(cls, body: str) -> str:
        referenced_fields(body)
        return body


class TemplateView(TemplateInput):
    id: int
    updated_at: datetime

    @classmethod
    def from_record(cls, row: PublicationTemplate) -> "TemplateView":
        return cls(id=row.id, name=row.name, body=row.body, updated_at=row.updated_at.replace(tzinfo=timezone.utc))


class TemplatePreviewRequest(BaseModel):
    vacancy_id: int


class TemplatePreview(BaseModel):
    text: str


def render_template(body: str, vacancy: Vacancy) -> str:
    fields = {key: getattr(vacancy, key) for key in referenced_fields(body)}
    missing = sorted(key for key, value in fields.items() if value is None or value == "")
    if missing:
        raise HTTPException(status_code=409, detail=f"У вакансії бракує полів: {', '.join(missing)}")
    return body.format_map(fields).strip()


def publication_templates_router(get_db) -> APIRouter:
    router = APIRouter(prefix="/api/publication-templates", tags=["publication templates"])
    DB = Annotated[AsyncSession, Depends(get_db)]

    async def require_template(db: AsyncSession, template_id: int) -> PublicationTemplate:
        found = await db.get(PublicationTemplate, template_id) if 0 < template_id < 2**63 else None
        if found is None:
            raise HTTPException(status_code=404, detail="Шаблон не знайдено")
        return found

    @router.get("")
    async def list_templates(
        db: DB, limit: int = Query(default=100, ge=1, le=200), offset: int = Query(default=0, ge=0),
    ) -> list[TemplateView]:
        rows = await db.scalars(select(PublicationTemplate).where(~library_template_condition()).order_by(
            PublicationTemplate.name_key, PublicationTemplate.id,
        ).limit(limit).offset(offset))
        return [TemplateView.from_record(row) for row in rows]

    @router.post("", status_code=201)
    async def create_template(data: TemplateInput, db: DB) -> TemplateView:
        statement = insert(PublicationTemplate).values(
            **data.model_dump(), name_key=" ".join(data.name.casefold().split()), updated_at=utc_now(),
        )
        row = await db.scalar(statement.on_conflict_do_nothing(
            index_elements=[PublicationTemplate.name_key],
        ).returning(PublicationTemplate))
        if row is None:
            raise HTTPException(status_code=409, detail="Шаблон із такою назвою вже існує")
        await db.commit()
        return TemplateView.from_record(row)

    @router.put("/{template_id}")
    async def update_template(template_id: int, data: TemplateInput, db: DB) -> TemplateView:
        row = await require_template(db, template_id)
        row.name = data.name
        row.name_key = " ".join(data.name.casefold().split())
        row.body = data.body
        row.updated_at = utc_now()
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(status_code=409, detail="Шаблон із такою назвою вже існує") from None
        return TemplateView.from_record(row)

    @router.get("/{template_id}")
    async def read_template(template_id: int, db: DB) -> TemplateView:
        return TemplateView.from_record(await require_template(db, template_id))

    @router.post("/{template_id}/preview")
    async def preview_template(template_id: int, data: TemplatePreviewRequest, db: DB) -> TemplatePreview:
        template = await require_template(db, template_id)
        vacancy = await require_vacancy(db, data.vacancy_id)
        return TemplatePreview(text=render_template(template.body, vacancy))

    return router

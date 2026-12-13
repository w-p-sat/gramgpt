import json
import unicodedata
from datetime import date, datetime, timezone
from hashlib import sha256
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models import Vacancy
from mailing_library import library_vacancy


VacancyStatus = Literal["draft", "verified", "archived"]


class VacancyInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    title: str = Field(min_length=1, max_length=160)
    country: str = Field(min_length=1, max_length=90)
    city: str | None = Field(default=None, max_length=120)
    salary: str | None = Field(default=None, max_length=200)
    terms: str | None = Field(default=None, max_length=4000)
    description: str = Field(min_length=1, max_length=8000)
    source: str = Field(min_length=1, max_length=2000)
    valid_until: date | None = None

    @field_validator("city", "salary", "terms")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        return value or None


class VacancyView(VacancyInput):
    id: int
    status: VacancyStatus
    verified_at: datetime | None
    created_at: datetime
    updated_at: datetime
    current: bool

    @classmethod
    def from_record(cls, row: Vacancy) -> "VacancyView":
        fields = {field: getattr(row, field) for field in VacancyInput.model_fields}
        return cls(
            **fields, id=row.id, status=row.status,
            verified_at=row.verified_at.replace(tzinfo=timezone.utc) if row.verified_at else None,
            created_at=row.created_at.replace(tzinfo=timezone.utc),
            updated_at=row.updated_at.replace(tzinfo=timezone.utc),
            current=is_current_vacancy(row),
        )


class VacancyVerification(BaseModel):
    expected_updated_at: AwareDatetime | None = None


class VacancyImportRequest(BaseModel):
    rows: list[object] = Field(min_length=1, max_length=500)


class VacancyImportIssue(BaseModel):
    row: int
    fields: list[str]


class VacancyImportResult(BaseModel):
    added: int
    duplicates: int
    invalid_rows: list[VacancyImportIssue]


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_current_vacancy(vacancy: Vacancy) -> bool:
    return (
        vacancy.status == "verified" and vacancy.verified_at is not None
        and vacancy.valid_until is not None and vacancy.valid_until >= utc_now().date()
    )


def vacancy_fields(data: VacancyInput) -> dict:
    identity = [
        " ".join(unicodedata.normalize("NFKC", value).casefold().split())
        for value in (data.title, data.country, data.city or "")
    ]
    identity.append(data.source)
    fingerprint = sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    return {**data.model_dump(), "fingerprint": fingerprint}


async def require_vacancy(db: AsyncSession, vacancy_id: int) -> Vacancy:
    vacancy = await db.get(Vacancy, vacancy_id) if 0 < vacancy_id < 2**63 else None
    if vacancy is None:
        raise HTTPException(status_code=404, detail="Вакансію не знайдено")
    return vacancy


def vacancy_router(get_db) -> APIRouter:
    router = APIRouter(prefix="/api/vacancies", tags=["vacancies"])
    DB = Annotated[AsyncSession, Depends(get_db)]

    @router.get("")
    async def list_vacancies(
        db: DB, status: VacancyStatus | None = None, limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[VacancyView]:
        # Службові вакансії матеріалів бібліотеки чат-розсилок керуються з самої бібліотеки.
        statement = select(Vacancy).where(~library_vacancy()).order_by(Vacancy.id.desc()).limit(limit).offset(offset)
        if status is not None:
            statement = statement.where(Vacancy.status == status)
        return [VacancyView.from_record(row) for row in await db.scalars(statement)]

    @router.post("", status_code=201)
    async def create_vacancy(data: VacancyInput, db: DB) -> VacancyView:
        now = utc_now()
        statement = insert(Vacancy).values(**vacancy_fields(data), status="draft", created_at=now, updated_at=now)
        vacancy = await db.scalar(statement.on_conflict_do_nothing(
            index_elements=[Vacancy.fingerprint],
        ).returning(Vacancy))
        if vacancy is None:
            raise HTTPException(status_code=409, detail="Така вакансія вже існує")
        await db.commit()
        return VacancyView.from_record(vacancy)

    @router.get("/{vacancy_id}")
    async def get_vacancy(vacancy_id: int, db: DB) -> VacancyView:
        return VacancyView.from_record(await require_vacancy(db, vacancy_id))

    @router.post("/import")
    async def import_vacancies(data: VacancyImportRequest, db: DB) -> VacancyImportResult:
        valid = {}
        issues = []
        now = utc_now()
        for number, row in enumerate(data.rows, start=1):
            try:
                vacancy = VacancyInput.model_validate(row)
            except ValidationError as error:
                fields = sorted({
                    ".".join(map(str, issue["loc"])) or "record"
                    for issue in error.errors(include_url=False, include_context=False, include_input=False)
                })
                issues.append(VacancyImportIssue(row=number, fields=fields))
                continue
            fields = vacancy_fields(vacancy)
            valid.setdefault(fields["fingerprint"], {**fields, "status": "draft", "created_at": now, "updated_at": now})

        added = 0
        if valid:
            statement = insert(Vacancy).values(list(valid.values()))
            inserted = await db.scalars(statement.on_conflict_do_nothing(
                index_elements=[Vacancy.fingerprint],
            ).returning(Vacancy.id))
            added = len(inserted.all())
            await db.commit()
        return VacancyImportResult(added=added, duplicates=len(data.rows) - len(issues) - added, invalid_rows=issues)

    @router.put("/{vacancy_id}")
    async def update_vacancy(vacancy_id: int, data: VacancyInput, db: DB) -> VacancyView:
        vacancy = await require_vacancy(db, vacancy_id)
        if vacancy.status == "archived":
            raise HTTPException(status_code=409, detail="Вакансію архівовано")
        fields = vacancy_fields(data)
        if all(getattr(vacancy, key) == value for key, value in fields.items()):
            return VacancyView.from_record(vacancy)
        try:
            changed = await db.scalar(update(Vacancy).where(
                Vacancy.id == vacancy_id, Vacancy.updated_at == vacancy.updated_at, Vacancy.status != "archived",
            ).values(**fields, status="draft", verified_at=None, updated_at=utc_now()).returning(Vacancy))
            if changed is None:
                raise HTTPException(status_code=409, detail="Вакансію вже змінено. Оновіть каталог")
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(status_code=409, detail="Така вакансія вже існує") from None
        return VacancyView.from_record(changed)

    @router.post("/{vacancy_id}/verify")
    async def verify_vacancy(vacancy_id: int, db: DB, data: VacancyVerification | None = None) -> VacancyView:
        vacancy = await require_vacancy(db, vacancy_id)
        now = utc_now()
        expected = data.expected_updated_at if data is not None else None
        if expected is not None and expected.astimezone(timezone.utc).replace(tzinfo=None) != vacancy.updated_at:
            raise HTTPException(status_code=409, detail="Вакансію вже змінено. Оновіть каталог")
        changed = await db.scalar(update(Vacancy).where(
            Vacancy.id == vacancy_id, Vacancy.updated_at == vacancy.updated_at,
            Vacancy.status != "archived", Vacancy.valid_until >= now.date(),
        ).values(status="verified", verified_at=now, updated_at=now).returning(Vacancy))
        if changed is None:
            raise HTTPException(status_code=409, detail="Для перевірки потрібна актуальна дата та чинна вакансія")
        await db.commit()
        return VacancyView.from_record(changed)

    @router.post("/{vacancy_id}/archive")
    async def archive_vacancy(vacancy_id: int, db: DB) -> VacancyView:
        vacancy = await require_vacancy(db, vacancy_id)
        if vacancy.status != "archived":
            vacancy.status = "archived"
            vacancy.updated_at = utc_now()
            await db.commit()
        return VacancyView.from_record(vacancy)

    return router

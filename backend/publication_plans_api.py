import asyncio
from datetime import datetime, time, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, Field, StrictBool
from sqlalchemy import and_, func, literal, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator_service import account_coordinator
from models import PublicationDraft, PublicationPlan, RecruitingSourcePolicy, TelegramChat, TelegramSourcePermission, Vacancy
from publication_sources_api import require_approved_publication_source
from vacancy_api import is_current_vacancy, utc_now


PlanStatus = Literal["planned", "processing", "published", "simulated", "cancelled", "failed", "review"]
RESERVED_PLAN_STATES = ("planned", "processing", "published", "review")


class PublicationPlanInput(BaseModel):
    draft_id: int = Field(gt=0, lt=2**63, strict=True)
    chat_id: int = Field(ge=-(2**63), lt=2**63, strict=True)
    scheduled_at: AwareDatetime
    rules_reviewed_at: AwareDatetime
    dry_run: StrictBool = True


class PublicationPlanView(BaseModel):
    id: int
    draft_id: int
    vacancy_id: int
    vacancy_title: str
    chat_id: int
    source_title: str
    scheduled_at: datetime
    status: PlanStatus
    dry_run: bool
    account_id: int | None
    telegram_message_id: int | None
    finished_at: datetime | None

    @classmethod
    def from_record(cls, row: PublicationPlan, vacancy_title: str, source_title: str) -> "PublicationPlanView":
        return cls(
            id=row.id, draft_id=row.draft_id, vacancy_id=row.vacancy_id, vacancy_title=vacancy_title,
            chat_id=row.chat_id, source_title=source_title, scheduled_at=row.scheduled_at.replace(tzinfo=timezone.utc),
            status=row.status, dry_run=row.dry_run, account_id=row.account_id, telegram_message_id=row.telegram_message_id,
            finished_at=row.finished_at.replace(tzinfo=timezone.utc) if row.finished_at else None,
        )


def publication_day_bounds(instant: datetime, zone: str) -> tuple[datetime, datetime]:
    tz = ZoneInfo(zone)
    day = instant.replace(tzinfo=timezone.utc).astimezone(tz).date()
    start = datetime.combine(day, time.min, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    return start, end


def publication_plans_router(get_db) -> APIRouter:
    router = APIRouter(prefix="/api/publication-plans", tags=["publication plans"])
    DB = Annotated[AsyncSession, Depends(get_db)]

    @router.get("")
    async def list_plans(
        db: DB, status: PlanStatus | None = None, limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> list[PublicationPlanView]:
        statement = (
            select(PublicationPlan, Vacancy.title, TelegramChat.title)
            .join(Vacancy, Vacancy.id == PublicationPlan.vacancy_id)
            .join(TelegramChat, TelegramChat.telegram_chat_id == PublicationPlan.chat_id)
            .order_by(PublicationPlan.scheduled_at, PublicationPlan.id)
            .limit(limit).offset(offset)
        )
        if status is not None:
            statement = statement.where(PublicationPlan.status == status)
        return [PublicationPlanView.from_record(*row) for row in await db.execute(statement)]

    @router.post("", status_code=201)
    async def create_plan(data: PublicationPlanInput, db: DB) -> PublicationPlanView:
        now = utc_now()
        scheduled = data.scheduled_at.astimezone(timezone.utc).replace(tzinfo=None)
        if scheduled <= now:
            raise HTTPException(status_code=422, detail="Виберіть майбутній час публікації")
        row = (await db.execute(
            select(PublicationDraft, Vacancy).join(Vacancy).where(PublicationDraft.id == data.draft_id)
        )).one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Чернетку не знайдено")
        draft, vacancy = row
        if (
            not is_current_vacancy(vacancy) or draft.vacancy_updated_at != vacancy.updated_at
            or scheduled.date() > vacancy.valid_until
        ):
            raise HTTPException(status_code=409, detail="Чернетка та вакансія мають бути актуальними на дату публікації")
        policy = await require_approved_publication_source(db, data.chat_id)
        revision = data.rules_reviewed_at.astimezone(timezone.utc).replace(tzinfo=None)
        if policy.updated_at != revision:
            raise HTTPException(status_code=409, detail="Перегляньте чинну редакцію правил джерела")
        settings = await asyncio.to_thread(account_coordinator.get_settings)
        quota = min(policy.max_posts_per_day, settings["maxPostsPerGroupPerDay"])
        day_start, day_end = publication_day_bounds(scheduled, policy.timezone)
        day_count = select(func.count()).select_from(PublicationPlan).where(
            PublicationPlan.chat_id == data.chat_id, PublicationPlan.status.in_(RESERVED_PLAN_STATES),
            PublicationPlan.scheduled_at >= day_start, PublicationPlan.scheduled_at < day_end,
        ).scalar_subquery()
        eligible = (
            select(
                PublicationDraft.id, Vacancy.id, RecruitingSourcePolicy.telegram_chat_id,
                literal(scheduled), RecruitingSourcePolicy.updated_at, literal(now), literal("planned"), literal(data.dry_run),
            )
            .select_from(PublicationDraft)
            .join(Vacancy, Vacancy.id == PublicationDraft.vacancy_id)
            .join(RecruitingSourcePolicy, RecruitingSourcePolicy.telegram_chat_id == data.chat_id)
            .join(TelegramSourcePermission, and_(
                TelegramSourcePermission.telegram_chat_id == data.chat_id,
                TelegramSourcePermission.operation == "recruiting_publication",
            ))
            .where(
                PublicationDraft.id == data.draft_id, Vacancy.updated_at == PublicationDraft.vacancy_updated_at,
                Vacancy.status == "verified", Vacancy.verified_at.is_not(None), Vacancy.valid_until >= scheduled.date(),
                RecruitingSourcePolicy.updated_at == revision, TelegramSourcePermission.allowed.is_(True),
                day_count < quota,
            )
        )
        statement = insert(PublicationPlan).from_select(
            ["draft_id", "vacancy_id", "chat_id", "scheduled_at", "policy_updated_at", "reviewed_at", "status", "dry_run"],
            eligible,
        )
        plan = await db.scalar(statement.on_conflict_do_nothing().returning(PublicationPlan))
        if plan is None:
            raise HTTPException(status_code=409, detail="Умови змінилися, вичерпано ліміт або вакансію вже заплановано")
        source = await db.get(TelegramChat, data.chat_id)
        await db.commit()
        return PublicationPlanView.from_record(plan, vacancy.title, source.title)

    @router.post("/{plan_id}/cancel")
    async def cancel_plan(plan_id: int, db: DB) -> PublicationPlanView:
        if not 0 < plan_id < 2**63:
            raise HTTPException(status_code=404, detail="Публікацію не знайдено")
        plan = await db.scalar(update(PublicationPlan).where(
            PublicationPlan.id == plan_id, PublicationPlan.status == "planned",
        ).values(status="cancelled", finished_at=utc_now()).returning(PublicationPlan))
        if plan is None:
            if await db.get(PublicationPlan, plan_id) is None:
                raise HTTPException(status_code=404, detail="Публікацію не знайдено")
            raise HTTPException(status_code=409, detail="Публікацію вже оброблено")
        vacancy = await db.get(Vacancy, plan.vacancy_id)
        source = await db.get(TelegramChat, plan.chat_id)
        await db.commit()
        return PublicationPlanView.from_record(plan, vacancy.title, source.title)

    return router

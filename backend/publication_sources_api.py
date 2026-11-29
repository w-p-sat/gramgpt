from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from chat_sync_service import write_source_permission
from models import RecruitingSourcePolicy, TelegramChat, TelegramSourcePermission
from vacancy_api import utc_now
from work_hours import validate_timezone_name


PUBLICATION_CHAT_TYPES = ("channel", "group", "supergroup")


class SourcePolicyInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    rules: str = Field(min_length=1, max_length=4000)
    timezone: str = Field(min_length=1, max_length=64)
    max_posts_per_day: int = Field(ge=1, le=2, strict=True)
    enabled: StrictBool = False

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, key: str) -> str:
        return validate_timezone_name(key)


class SourcePolicyView(SourcePolicyInput):
    telegram_chat_id: int
    title: str
    chat_type: str
    updated_at: datetime

    @classmethod
    def from_record(cls, policy: RecruitingSourcePolicy, chat: TelegramChat, enabled: bool) -> "SourcePolicyView":
        return cls(
            telegram_chat_id=policy.telegram_chat_id, title=chat.title, chat_type=chat.chat_type,
            rules=policy.rules, timezone=policy.timezone, max_posts_per_day=policy.max_posts_per_day,
            enabled=enabled, updated_at=policy.updated_at.replace(tzinfo=timezone.utc),
        )


def source_policy_query():
    return (
        select(RecruitingSourcePolicy, TelegramChat, TelegramSourcePermission.allowed)
        .join(TelegramChat, TelegramChat.telegram_chat_id == RecruitingSourcePolicy.telegram_chat_id)
        .outerjoin(TelegramSourcePermission, and_(
            TelegramSourcePermission.telegram_chat_id == TelegramChat.telegram_chat_id,
            TelegramSourcePermission.operation == "recruiting_publication",
        ))
        .where(TelegramChat.chat_type.in_(PUBLICATION_CHAT_TYPES))
    )


async def require_approved_publication_source(db: AsyncSession, chat_id: int) -> RecruitingSourcePolicy:
    found = (await db.execute(source_policy_query().where(
        RecruitingSourcePolicy.telegram_chat_id == chat_id, TelegramSourcePermission.allowed.is_(True),
    ))).first()
    if found is None:
        raise HTTPException(status_code=409, detail="Потрібне погоджене джерело з правилами публікації")
    return found[0]


def publication_sources_router(get_db) -> APIRouter:
    router = APIRouter(prefix="/api/publication-sources", tags=["publication sources"])
    DB = Annotated[AsyncSession, Depends(get_db)]

    @router.get("")
    async def list_publication_sources(
        db: DB, limit: int = Query(default=100, ge=1, le=200), offset: int = Query(default=0, ge=0),
        chat_id: int | None = Query(default=None, ge=-(2**63), lt=2**63),
    ) -> list[SourcePolicyView]:
        query = source_policy_query()
        if chat_id is not None:
            query = query.where(TelegramChat.telegram_chat_id == chat_id)
        rows = await db.execute(query.order_by(
            TelegramChat.title, TelegramChat.telegram_chat_id,
        ).limit(limit).offset(offset))
        return [SourcePolicyView.from_record(policy, chat, bool(allowed)) for policy, chat, allowed in rows]

    @router.put("/{chat_id}")
    async def save_source_policy(chat_id: int, data: SourcePolicyInput, db: DB) -> SourcePolicyView:
        chat = await db.get(TelegramChat, chat_id) if -(2**63) <= chat_id < 2**63 else None
        if chat is None or chat.chat_type not in PUBLICATION_CHAT_TYPES:
            raise HTTPException(status_code=404, detail="Групу або канал не знайдено")
        fields = data.model_dump(exclude={"enabled"})
        statement = insert(RecruitingSourcePolicy).values(
            telegram_chat_id=chat_id, **fields, updated_at=utc_now(),
        )
        await db.execute(statement.on_conflict_do_update(
            index_elements=[RecruitingSourcePolicy.telegram_chat_id],
            set_={**fields, "updated_at": statement.excluded.updated_at},
            where=or_(*(getattr(RecruitingSourcePolicy, key) != value for key, value in fields.items())),
        ))
        await write_source_permission(db, chat_id, "recruiting_publication", data.enabled)
        await db.commit()
        policy = await db.get(RecruitingSourcePolicy, chat_id)
        return SourcePolicyView.from_record(policy, chat, data.enabled)

    return router

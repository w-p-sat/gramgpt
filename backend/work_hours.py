from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import CoordinatorRoleWorkHours, TelegramAccountWorkHours


LOCAL_TIME = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"


def validate_timezone_name(key: str) -> str:
    try:
        ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Unknown IANA timezone") from None
    return key


def local_day_bounds(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)
    return start, end


class WorkWindow(BaseModel):
    weekday: int = Field(ge=0, le=6, strict=True)
    start: str = Field(pattern=LOCAL_TIME)
    end: str = Field(pattern=LOCAL_TIME)

    @model_validator(mode="after")
    def validate_duration(self):
        if self.start == self.end:
            raise ValueError("Work window must have distinct start and end times")
        return self


class WorkHours(BaseModel):
    timezone: str = Field(min_length=1, max_length=64)
    windows: list[WorkWindow] = Field(max_length=28)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, key: str) -> str:
        return validate_timezone_name(key)


def work_hours_allow(zone: str, windows: list[dict], instant: datetime) -> bool:
    try:
        local = instant.astimezone(ZoneInfo(zone))
    except (ZoneInfoNotFoundError, ValueError):
        return False

    weekday = local.weekday()
    minute = local.strftime("%H:%M")
    for window in windows:
        start, end, day = window["start"], window["end"], window["weekday"]
        if start < end:
            if weekday == day and start <= minute < end:
                return True
        elif (weekday == day and minute >= start) or ((weekday - 1) % 7 == day and minute < end):
            return True
    return False


async def working_revisions(db: AsyncSession, model: type, instant: datetime) -> list[str]:
    rows = await db.scalars(select(model))
    return [row.revision for row in rows if work_hours_allow(row.timezone, row.windows, instant)]


async def save_work_hours(
    db: AsyncSession, model: type[CoordinatorRoleWorkHours] | type[TelegramAccountWorkHours],
    identity: str | int, hours: WorkHours,
) -> None:
    key = model.role if model is CoordinatorRoleWorkHours else model.account_id
    fields = {**hours.model_dump(), "revision": uuid4().hex}
    statement = insert(model).values({key: identity, **fields})
    await db.execute(statement.on_conflict_do_update(index_elements=[key], set_=fields))
    await db.commit()

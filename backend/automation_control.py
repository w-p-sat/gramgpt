from datetime import datetime, timezone

from pydantic import BaseModel, StrictBool
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import AutomationControl, CoordinatorControl


class AutomationSwitch(BaseModel):
    enabled: StrictBool


class AutomationState(BaseModel):
    enabled: bool = False
    emergency_stopped: bool = False


def emergency_latched():
    return select(AutomationControl.id).where(
        AutomationControl.id == 1, AutomationControl.emergency_stopped.is_(True),
    ).exists()


def automation_allowed(*, allow_paused: bool = False):
    enabled = select(AutomationControl.id).where(
        AutomationControl.id == 1, AutomationControl.enabled.is_(True), AutomationControl.emergency_stopped.is_(False),
    ).exists()
    if allow_paused:
        return enabled
    return and_(enabled, ~select(CoordinatorControl.id).where(coordinator_pause_condition()).exists())


def coordinator_pause_condition():
    utc_now = datetime.now(timezone.utc).replace(tzinfo=None)
    return and_(CoordinatorControl.id == 1, or_(
        CoordinatorControl.pause_reason != "rate_limit", CoordinatorControl.paused_until.is_(None),
        CoordinatorControl.paused_until > utc_now,
    ))


async def get_automation(db: AsyncSession) -> AutomationState:
    row = await db.get(AutomationControl, 1)
    return AutomationState.model_validate(row, from_attributes=True) if row is not None else AutomationState()


async def set_automation(db: AsyncSession, enabled: bool) -> bool:
    statement = insert(AutomationControl).values(id=1, enabled=enabled)
    saved = await db.scalar(statement.on_conflict_do_update(
        index_elements=[AutomationControl.id], set_={"enabled": enabled},
        where=AutomationControl.emergency_stopped.is_(False) if enabled else None,
    ).returning(AutomationControl.id))
    await db.commit()
    return saved is not None


async def emergency_stop(db: AsyncSession) -> None:
    fields = {"enabled": False, "emergency_stopped": True}
    statement = insert(AutomationControl).values(id=1, **fields)
    await db.execute(statement.on_conflict_do_update(index_elements=[AutomationControl.id], set_=fields))
    await db.commit()


async def reset_emergency(db: AsyncSession) -> None:
    await db.execute(update(AutomationControl).where(
        AutomationControl.id == 1, AutomationControl.emergency_stopped.is_(True),
    ).values(enabled=False, emergency_stopped=False))
    await db.commit()

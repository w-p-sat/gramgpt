import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from math import ceil

from sqlalchemy import DateTime, Integer, String, delete, func, select, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Mapped, mapped_column
from telethon.errors import FloodWaitError

from database import Base

PARSER_TASKS = ("group_search", "parser_read")
BASE_GLOBAL = 3
BASE_ACCOUNT = 4
MAX_PENALTY = 2
QUIET_PERIOD = timedelta(hours=12)
MAX_WAIT = timedelta(seconds=30)
RETENTION = timedelta(days=2)
# Time an RPC itself may take after its slot, kept free inside the task budget.
RPC_MARGIN = timedelta(seconds=10)
# Telethon's own session bookkeeping on every connection. They are counted, not paced:
# pacing them made each task wait for several 9 s slots before its first search.
SESSION_METHODS = frozenset({"GetStateRequest", "GetDifferenceRequest"})
_scope = ContextVar("parser_telegram_load", default=None)


class ParserRpcState(Base):
    __tablename__ = "parser_rpc_state"

    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    next_at: Mapped[datetime | None] = mapped_column(DateTime)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime)
    last_flood_at: Mapped[datetime | None] = mapped_column(DateTime)
    penalty: Mapped[int] = mapped_column(Integer, default=0)


class ParserRpcMinute(Base):
    __tablename__ = "parser_rpc_minute"

    minute: Mapped[datetime] = mapped_column(DateTime, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    lane: Mapped[str] = mapped_column(String(24), primary_key=True)
    method: Mapped[str] = mapped_column(String(80), primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, default=0)


class ParserCoolingDown(Exception):
    def __init__(self, until):
        super().__init__("Parser Telegram cooldown")
        self.until = until


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def remaining_penalty(row, instant):
    if not row or not row.last_flood_at:
        return 0
    quiet_start = max(row.last_flood_at, row.cooldown_until or row.last_flood_at)
    return max(0, row.penalty - max(0, (instant - quiet_start) // QUIET_PERIOD))


def dispatch_ready(now):
    return ~select(ParserRpcState.account_id).where(
        ParserRpcState.account_id == 0,
        ParserRpcState.cooldown_until > now,
    ).correlate(None).exists()


async def apply_cooldown(db, account_id, until, instant):
    for identifier in (0, account_id):
        state = await db.get(ParserRpcState, identifier)
        if state is None:
            state = ParserRpcState(account_id=identifier, penalty=0)
            db.add(state)
        prior = remaining_penalty(state, instant)
        state.cooldown_until = max(until, state.cooldown_until or until)
        state.last_flood_at = instant
        state.penalty = min(MAX_PENALTY, prior + 1)


async def seed_existing_cooldown(db, instant):
    from models import CoordinatorRestriction, CoordinatorTask

    deadlines = (await db.execute(select(CoordinatorRestriction.subject_id, CoordinatorRestriction.retry_at)
        .join(CoordinatorTask, CoordinatorTask.id == CoordinatorRestriction.task_id).where(
            CoordinatorRestriction.scope == "account", CoordinatorRestriction.recovered_at.is_(None),
            CoordinatorRestriction.retry_at > instant, CoordinatorTask.task_type.in_(PARSER_TASKS),
        ))).all()
    existing = await db.get(ParserRpcState, 0)
    for account_id, until in deadlines:
        if existing and existing.cooldown_until and existing.cooldown_until >= until:
            continue
        await apply_cooldown(db, account_id, until, instant)


async def reserve_rpc(sessions, account_id, lane, methods, *, clock=None, sleep=None, budget=None, paced=True):
    """Reserve the next shared and per-account RPC slot, then wait for it.

    Slots are handed out in order, so concurrent tasks never fire together after a pause.
    A slot further than MAX_WAIT ahead, or one the task's remaining budget cannot fit,
    returns the task to the queue instead of letting it time out. Unpaced calls are only counted.
    """
    from automation_control import automation_allowed

    clock, sleep = clock or utc_now, sleep or asyncio.sleep
    async with sessions() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        instant = clock()
        states = [await db.get(ParserRpcState, identifier) for identifier in (0, account_id)]
        cooldown = max((row.cooldown_until for row in states if row and row.cooldown_until), default=instant)
        if cooldown > instant:
            raise ParserCoolingDown(cooldown)
        if not await db.scalar(select(automation_allowed())):
            raise ParserCoolingDown(instant + timedelta(seconds=30))
        slot = max([instant, *(row.next_at for row in states if row and row.next_at)]) if paced else instant
        limit = MAX_WAIT if budget is None else min(MAX_WAIT, budget - RPC_MARGIN)
        if slot - instant > limit:
            raise ParserCoolingDown(max(slot, instant + timedelta(seconds=1)))
        for index, (identifier, spacing) in enumerate(((0, BASE_GLOBAL), (account_id, BASE_ACCOUNT))):
            if not paced:
                break
            row = states[index]
            if row is None:
                row = ParserRpcState(account_id=identifier, penalty=0)
                db.add(row)
            row.next_at = slot + timedelta(seconds=spacing * (1 + remaining_penalty(row, instant)) * len(methods))
        minute = slot.replace(second=0, microsecond=0)
        for method in methods:
            statement = insert(ParserRpcMinute).values(
                minute=minute, account_id=account_id, lane=lane, method=method, calls=1,
            )
            await db.execute(statement.on_conflict_do_update(
                index_elements=["minute", "account_id", "lane", "method"],
                set_={"calls": ParserRpcMinute.calls + 1},
            ))
        await db.execute(delete(ParserRpcMinute).where(ParserRpcMinute.minute < minute - RETENTION))
        await db.commit()
    await sleep(max(0.0, (slot - instant).total_seconds()))


@contextmanager
def parser_load_scope(sessions, account_id, lane, *, budget=None):
    """budget: seconds the surrounding task may still spend, so pacing never outlasts its timeout."""
    deadline = None if budget is None else asyncio.get_running_loop().time() + budget
    token = _scope.set((sessions, account_id, lane, deadline))
    try:
        yield
    finally:
        _scope.reset(token)


def session_call(request):
    name = type(request).__name__
    if name in SESSION_METHODS:
        return True
    # get_me(): users.getUsers for the own account only.
    return name == "GetUsersRequest" and all(type(item).__name__ == "InputUserSelf" for item in getattr(request, "id", ()) or ())


def parser_client(client):
    scope = _scope.get()
    if scope is None or not hasattr(type(client), "_call"):
        return client
    sessions, account_id, lane, deadline = scope
    original = client._call
    connect = client.connect
    client._request_retries = 0

    async def guarded_connect(*args, **kwargs):
        from automation_control import automation_allowed

        async with sessions() as db:
            instant = utc_now()
            states = [await db.get(ParserRpcState, identifier) for identifier in (0, account_id)]
            cooldown = max((row.cooldown_until for row in states if row and row.cooldown_until), default=instant)
            if cooldown > instant:
                raise ParserCoolingDown(cooldown)
            if not await db.scalar(select(automation_allowed())):
                raise ParserCoolingDown(instant + timedelta(seconds=30))
            # Do not open a connection whose first paced request could not run in time.
            slot = max([instant, *(row.next_at for row in states if row and row.next_at)])
            limit = MAX_WAIT if deadline is None else min(
                MAX_WAIT, timedelta(seconds=deadline - asyncio.get_running_loop().time()) - RPC_MARGIN)
            if slot - instant > limit:
                raise ParserCoolingDown(max(slot, instant + timedelta(seconds=1)))
        return await connect(*args, **kwargs)

    async def paced_call(sender, request, *args, **kwargs):
        requests = request if isinstance(request, (list, tuple)) else (request,)
        if not requests:
            return await original(sender, request, *args, **kwargs)
        budget = None if deadline is None else timedelta(seconds=deadline - asyncio.get_running_loop().time())
        await reserve_rpc(sessions, account_id, lane, [type(item).__name__ for item in requests],
                          budget=budget, paced=not all(session_call(item) for item in requests))
        try:
            return await original(sender, request, *args, **kwargs)
        except FloodWaitError as error:
            instant = utc_now()
            async with sessions() as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                await apply_cooldown(db, account_id, instant + timedelta(seconds=max(1, error.seconds or 1)), instant)
                await db.commit()
            raise

    client._call = paced_call
    client.connect = guarded_connect
    return client


async def load_status(db, instant=None):
    instant = instant or utc_now()
    state = await db.get(ParserRpcState, 0)
    deadline = state.cooldown_until if state and state.cooldown_until and state.cooldown_until > instant else None
    since = (instant - timedelta(minutes=5)).replace(second=0, microsecond=0)
    bucket = instant.replace(second=0, microsecond=0)
    # Paced requests only; Telethon's per-connection bookkeeping is reported separately.
    bookkeeping = ParserRpcMinute.method.in_(SESSION_METHODS | {"GetUsersRequest"})
    window = (ParserRpcMinute.minute >= since, ParserRpcMinute.minute < bucket)
    rows = (await db.execute(select(ParserRpcMinute.lane, func.sum(ParserRpcMinute.calls)).where(
        *window, ~bookkeeping,
    ).group_by(ParserRpcMinute.lane))).all()
    by_lane = {lane: round(count / 5, 2) for lane, count in rows}
    session_calls = await db.scalar(select(func.sum(ParserRpcMinute.calls)).where(*window, bookkeeping)) or 0
    return {
        "cooldown_until": (deadline.isoformat() + "Z") if deadline else None,
        "cooldown_seconds": ceil((deadline - instant).total_seconds()) if deadline else 0,
        "server_time": instant.isoformat() + "Z",
        "rpc_per_minute": round(sum(by_lane.values()), 2), "by_lane": by_lane,
        "session_calls_per_minute": round(session_calls / 5, 2),
        "global_interval_seconds": BASE_GLOBAL * (1 + remaining_penalty(state, instant)),
    }

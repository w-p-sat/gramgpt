import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from math import ceil

from sqlalchemy import DateTime, Integer, String, delete, func, or_, select, text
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
ADMIT_BACKLOG = timedelta(seconds=4)
RETENTION = timedelta(days=2)
# Time an RPC itself may take after its slot, kept free inside the task budget.
RPC_MARGIN = timedelta(seconds=10)
# Time budget of one parser task and the paced requests a typical task needs (resolve or
# search, then full metadata, plus one spare). Together with the current shared interval they
# bound how many parser tasks can run at once without returning each other to the queue.
TASK_BUDGET = timedelta(seconds=50)
RPC_PER_TASK = 3
# One @en_SearchBot step is a short dialog: read the chat, press or send, then poll for the reply,
# about ten paced requests. Within the shared interval it needs more time than a search task;
# with 50 s it was returned to the queue mid-step and repeated from the start, never finishing.
# The request rate is unchanged: only the time the step may wait for its slots grows.
BOT_TASK_BUDGET = timedelta(seconds=150)


def task_budget(lane):
    return BOT_TASK_BUDGET if lane == "bot" else TASK_BUDGET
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


class ParserFlood(Base):
    """One Telegram restriction received by the parser and how far it was shown to reach.

    unknown: protective pause of the whole parser until `until`.
    shared: several accounts were restricted close together; whole-parser pause as well.
    individual: other accounts completed the same operation after the restriction; only this
    account waits. The duration is never used as evidence.
    """

    __tablename__ = "parser_flood"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    method: Mapped[str | None] = mapped_column(String(80))
    at: Mapped[datetime] = mapped_column(DateTime)
    until: Mapped[datetime] = mapped_column(DateTime, index=True)
    scope: Mapped[str] = mapped_column(String(12), default="unknown")
    witnesses: Mapped[str] = mapped_column(String(200), default="")


# Restrictions of two accounts this close together are treated as one shared restriction.
SHARED_WINDOW = timedelta(minutes=30)
# Other accounts that must complete the same operation, sent after the restriction, before it is
# called individual. Nothing is sent to find out: only requests already in flight count.
INDIVIDUAL_WITNESSES = 2
# The coordinator stores the same deadline a moment later than the pacing layer.
DEADLINE_TOLERANCE = timedelta(minutes=2)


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


def dispatch_ready(now, *, admit=True):
    """No shared pause; with admit, also no backlog beyond ADMIT_BACKLOG.

    Admission keeps the tasks in flight to what the shared rate can serve, so a started
    task gets its next requests in time instead of being returned and repeated.
    """
    busy = ParserRpcState.cooldown_until > now
    if admit:
        busy = or_(busy, ParserRpcState.next_at > now + ADMIT_BACKLOG)
    return ~select(ParserRpcState.account_id).where(ParserRpcState.account_id == 0, busy).correlate(None).exists()


def parser_capacity(state, instant):
    """Parser tasks the shared rate can serve at once within their time budget.

    Running more only makes them wait for each other's slots until their budget runs out;
    every return to the queue then repeats the connection and the requests already made.
    """
    interval = BASE_GLOBAL * (1 + remaining_penalty(state, instant))
    return max(1, int((TASK_BUDGET - RPC_MARGIN).total_seconds() // (interval * RPC_PER_TASK)))


async def active_floods(db, instant):
    return list(await db.scalars(select(ParserFlood).where(ParserFlood.until > instant).order_by(ParserFlood.id)))


async def record_flood(db, account_id, until, instant, method):
    """Store a restriction; one of another account nearby makes both shared."""
    nearby = [row for row in await active_floods(db, instant)
              if row.account_id != account_id and row.at > instant - SHARED_WINDOW]
    for row in nearby:
        row.scope = "shared"
    db.add(ParserFlood(account_id=account_id, method=method, at=instant, until=until,
                       scope="shared" if nearby else "unknown", witnesses=""))
    return max([until, *(row.until for row in nearby)])


async def note_success(db, account_id, method, sent_at, instant):
    """A request sent after a restriction succeeded: evidence about how far the restriction reaches.

    Returns True when the whole-parser pause was narrowed to the restricted account. The account's
    own deadline and the slower shared pace stay.
    """
    changed = False
    floods = await active_floods(db, instant)
    for row in floods:
        if row.scope != "unknown" or row.method != method or row.account_id == account_id or row.at >= sent_at:
            continue
        seen = set(filter(None, row.witnesses.split(",")))
        if str(account_id) in seen:
            continue
        seen.add(str(account_id))
        row.witnesses = ",".join(sorted(seen, key=int))
        changed = True
        if len(seen) < INDIVIDUAL_WITNESSES:
            continue
        row.scope = "individual"
        state = await db.get(ParserRpcState, 0)
        # A pause that no recorded restriction explains is left alone.
        if state and state.cooldown_until and any(
                abs(state.cooldown_until - item.until) <= DEADLINE_TOLERANCE for item in floods):
            state.cooldown_until = max([instant, *(item.until for item in floods if item.scope != "individual")])
    return changed


async def apply_cooldown(db, account_id, until, instant, method=None):
    shared_until = await record_flood(db, account_id, until, instant, method)
    for identifier in (0, account_id):
        state = await db.get(ParserRpcState, identifier)
        if state is None:
            state = ParserRpcState(account_id=identifier, penalty=0)
            db.add(state)
        prior = remaining_penalty(state, instant)
        deadline = until if identifier else shared_until
        state.cooldown_until = max(deadline, state.cooldown_until or deadline)
        state.last_flood_at = instant
        state.penalty = min(MAX_PENALTY, prior + 1)


async def seed_existing_cooldown(db, instant):
    from models import CoordinatorRestriction, CoordinatorTask

    deadlines = (await db.execute(select(CoordinatorRestriction.subject_id, CoordinatorRestriction.retry_at)
        .join(CoordinatorTask, CoordinatorTask.id == CoordinatorRestriction.task_id).where(
            CoordinatorRestriction.scope == "account", CoordinatorRestriction.recovered_at.is_(None),
            CoordinatorRestriction.retry_at > instant, CoordinatorTask.task_type.in_(PARSER_TASKS),
        ))).all()
    floods = await active_floods(db, instant)
    existing = await db.get(ParserRpcState, 0)
    for account_id, until in deadlines:
        # A restriction already accounted for, whatever its scope, is not a new one after a restart.
        if any(row.account_id == account_id and row.until >= until - DEADLINE_TOLERANCE for row in floods):
            continue
        if existing and existing.cooldown_until and existing.cooldown_until >= until - DEADLINE_TOLERANCE:
            continue
        await apply_cooldown(db, account_id, until, instant)


async def reserve_rpc(sessions, account_id, lane, methods, *, clock=None, sleep=None, budget=None, paced=True,
                      patient=False):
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
        limit = MAX_WAIT if budget is None else (budget - RPC_MARGIN if patient else min(MAX_WAIT, budget - RPC_MARGIN))
        if paced and slot - instant > limit:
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


class LoadScope:
    """Pacing context of one coordinator task; `started` turns on after its first paced request."""

    def __init__(self, sessions, account_id, lane, deadline):
        self.sessions, self.account_id, self.lane, self.deadline = sessions, account_id, lane, deadline
        self.started = False

    def budget(self):
        if self.deadline is None:
            return None
        return timedelta(seconds=self.deadline - asyncio.get_running_loop().time())


@contextmanager
def parser_load_scope(sessions, account_id, lane, *, budget=None):
    """budget: seconds the surrounding task may still spend, so pacing never outlasts its timeout."""
    deadline = None if budget is None else asyncio.get_running_loop().time() + budget
    token = _scope.set(LoadScope(sessions, account_id, lane, deadline))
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


async def _admit_connection(scope):
    from automation_control import automation_allowed

    async with scope.sessions() as db:
        instant = utc_now()
        states = [await db.get(ParserRpcState, identifier) for identifier in (0, scope.account_id)]
        cooldown = max((row.cooldown_until for row in states if row and row.cooldown_until), default=instant)
        if cooldown > instant:
            raise ParserCoolingDown(cooldown)
        if not await db.scalar(select(automation_allowed())):
            raise ParserCoolingDown(instant + timedelta(seconds=30))
        # Do not open a connection whose first paced request could not run in time.
        slot = max([instant, *(row.next_at for row in states if row and row.next_at)])
        budget = scope.budget()
        limit = MAX_WAIT if budget is None else min(MAX_WAIT, budget - RPC_MARGIN)
        if slot - instant > limit:
            raise ParserCoolingDown(max(slot, instant + timedelta(seconds=1)))


async def _note_success(scope, method, sent_at):
    """Cheap read on every paced request; a write only while a restriction awaits evidence."""
    instant = utc_now()
    async with scope.sessions() as db:
        if not await db.scalar(select(ParserFlood.id).where(
                ParserFlood.until > instant, ParserFlood.at < sent_at, ParserFlood.scope == "unknown",
                ParserFlood.method == method, ParserFlood.account_id != scope.account_id).limit(1)):
            return
        await db.rollback()
        await db.execute(text("BEGIN IMMEDIATE"))
        if await note_success(db, scope.account_id, method, sent_at, instant):
            await db.commit()


def parser_client(client):
    """Route a client's requests through the pacing of whichever parser task is using it."""
    created = _scope.get()
    if created is None or not hasattr(type(client), "_call"):
        return client
    original = client._call
    connect = client.connect
    client._request_retries = 0

    async def guarded_connect(*args, **kwargs):
        await _admit_connection(_scope.get() or created)
        return await connect(*args, **kwargs)

    async def paced_call(sender, request, *args, **kwargs):
        scope = _scope.get() or created
        requests = request if isinstance(request, (list, tuple)) else (request,)
        if not requests:
            return await original(sender, request, *args, **kwargs)
        paced = not all(session_call(item) for item in requests)
        if not paced and _scope.get() is None:
            # Telethon's own update loop on a pooled client runs outside any task; its
            # bookkeeping requests must not raise there, or the loop dies.
            return await original(sender, request, *args, **kwargs)
        budget = scope.budget()
        # Once a task has spent requests, it waits for its whole remaining budget: finishing it
        # is cheaper than returning it to the queue and repeating them later.
        await reserve_rpc(scope.sessions, scope.account_id, scope.lane, [type(item).__name__ for item in requests],
                          budget=budget, paced=paced, patient=paced and scope.started)
        scope.started = scope.started or paced
        method = type(requests[0]).__name__
        sent_at = utc_now()
        try:
            result = await original(sender, request, *args, **kwargs)
            if paced:
                await _note_success(scope, method, sent_at)
            return result
        except FloodWaitError as error:
            instant = utc_now()
            async with scope.sessions() as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                await apply_cooldown(db, scope.account_id,
                                     instant + timedelta(seconds=max(1, error.seconds or 1)), instant, method)
                await db.commit()
            raise

    client._call = paced_call
    client.connect = guarded_connect
    return client


# One reusable connection per parser account. Reconnecting cost 3-4 Telethon bookkeeping
# requests (getState, getDifference, getUsers) per task. Borrowing is exclusive: callers hold
# the per-account lock of guarded_telegram_read, and an idle client closes after POOL_IDLE.
POOL_IDLE = 300
_pool = {}


async def close_parser_client(phone):
    entry = _pool.pop(phone, None)
    if entry is not None:
        try:
            await entry[0].disconnect()
        except Exception:
            pass


async def close_parser_clients():
    for phone in list(_pool):
        await close_parser_client(phone)


def _expire(phone, stamp):
    entry = _pool.get(phone)
    if entry is not None and entry[1] == stamp:
        asyncio.get_running_loop().create_task(close_parser_client(phone))


@asynccontextmanager
async def pooled_parser_client(phone, factory):
    entry = _pool.pop(phone, None)
    client = entry[0] if entry is not None else None
    if client is not None and (_scope.get() is None or not client.is_connected()):
        await _disconnect_quietly(client)
        client = None
    if client is None:
        client = parser_client(factory())
        await client.connect()
    reusable = False
    try:
        yield client
        reusable = _scope.get() is not None
    except ParserCoolingDown:
        # Returned to the queue by pacing, not by Telegram: the connection stays valid.
        reusable = _scope.get() is not None
        raise
    finally:
        if reusable and client.is_connected():
            loop = asyncio.get_running_loop()
            stamp = loop.time()
            _pool[phone] = (client, stamp)
            loop.call_later(POOL_IDLE, _expire, phone, stamp)
        else:
            await _disconnect_quietly(client)


async def _disconnect_quietly(client):
    try:
        await client.disconnect()
    except Exception:
        pass


async def shared_pause(db, instant=None):
    """End of the current whole-parser pause (aware UTC), or None."""
    instant = instant or utc_now()
    until = await db.scalar(select(ParserRpcState.cooldown_until).where(ParserRpcState.account_id == 0))
    return until.replace(tzinfo=timezone.utc) if until and until > instant else None


async def flood_list(db, instant):
    """Active restrictions for the operator; the account is identified by its name in GramGPT."""
    from models import TelegramAccount

    rows = (await db.execute(select(ParserFlood, TelegramAccount.name).outerjoin(
        TelegramAccount, TelegramAccount.id == ParserFlood.account_id,
    ).where(ParserFlood.until > instant).order_by(ParserFlood.until.desc()))).all()
    latest = {}
    for row, name in rows:
        latest.setdefault((row.account_id, row.method), {
            "account_id": row.account_id, "account_name": name, "method": row.method, "scope": row.scope,
            "at": row.at.isoformat() + "Z", "until": row.until.isoformat() + "Z"})
    return list(latest.values())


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
        "server_time": instant.isoformat() + "Z", "floods": await flood_list(db, instant),
        "rpc_per_minute": round(sum(by_lane.values()), 2), "by_lane": by_lane,
        "session_calls_per_minute": round(session_calls / 5, 2),
        "global_interval_seconds": BASE_GLOBAL * (1 + remaining_penalty(state, instant)),
    }

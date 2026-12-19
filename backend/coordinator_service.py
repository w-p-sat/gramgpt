
import asyncio
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import uuid4

from sqlalchemy import and_, case, delete, func, literal, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased
from pydantic import AwareDatetime, BaseModel, Field, StrictBool
from telethon.errors import FloodWaitError, SlowModeWaitError, UnauthorizedError

from account_antispam import antispam_blocked, record_publication_block
from automation_control import account_restricted, automation_allowed, operation_restricted
from account_operations import operation_running
from models import (
    CoordinatorControl, CoordinatorDispatchLease, CoordinatorRestriction, CoordinatorRoleWorkHours,
    CoordinatorSchedule, CoordinatorTask, CoordinatorTaskActivity, PublicationPlan,
    TelegramAccount, TelegramAccountAvailability, TelegramAccountWorkHours,
    TelegramAccountChat, TelegramChat, TelegramSourcePermission,
)
from publication_rules import current_publication
from mailing_rules import (
    MailingMaterialError, finish_mailing_runs, mailing_account_allowed, mailing_account_pace, mailing_dispatch_allowed,
    mailing_plan_current, mailing_plan_paused, mailing_task_capacity,
)
from mailing_models import MailingRun, MailingSlot
from mailing_groups import MANUAL_RECOVERY, MailingAccountBlocked
from telegram_service import DialogSyncError, check_telegram_account
from work_hours import working_revisions
from parser_service import eligible_for_parser_task
from group_discovery_models import GroupSearchRun
from math import ceil
from parser_dispatch import sqlite_busy
from parser_telegram_load import (
    PARSER_TASKS, ParserCoolingDown, ParserRpcState, dispatch_ready, parser_capacity, parser_load_scope,
    task_budget,
    seed_existing_cooldown,
)


TaskType = Literal["monitoring", "inbound", "sync", "publication", "ai_analysis", "parser_read", "group_search"]
TaskStatus = Literal["pending", "running", "completed", "failed"]
TaskHandler = Callable[[AsyncSession, CoordinatorTask], Awaitable[None]]
logger = logging.getLogger(__name__)


def account_task_load(account_id, states):
    task = aliased(CoordinatorTask)
    return select(func.count()).where(
        task.account_id == account_id, task.status.in_(states),
    ).correlate_except(task).scalar_subquery()
DEFAULT_TASK_PRIORITIES = {
    "monitoring": 0, "inbound": 0, "sync": 0, "publication": 0, "ai_analysis": 0,
}
RESTARTABLE_TASK_TYPES = frozenset(("sync", "monitoring", "ai_analysis", "parser_read", "group_search"))
DISPATCH_HEARTBEAT_SECONDS = 5
DISPATCH_LEASE_SECONDS = 120
SHUTDOWN_GRACE_SECONDS = 5


class CoordinatorQueueFull(Exception):
    pass


class CoordinatorAlreadyRunning(Exception):
    pass


class TaskActivityEntry(BaseModel):
    task_id: int
    attempt: int
    task_type: TaskType
    account_id: int | None
    status: str
    error_category: str | None
    occurred_at: datetime
    duration_ms: int


class CoordinatorTaskEntry(BaseModel):
    id: int
    task_type: TaskType
    status: TaskStatus
    priority: int
    account_id: int | None
    chat_id: int | None
    attempts: int
    last_error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class CoordinatorScheduleRequest(BaseModel):
    task_type: Literal["monitoring", "sync", "publication", "ai_analysis"]
    chat_id: int | None = Field(default=None, ge=-(2**63), le=2**63 - 1, strict=True)
    account_id: int | None = Field(default=None, gt=0, le=2**63 - 1, strict=True)
    run_at: AwareDatetime
    interval_seconds: int | None = Field(default=None, ge=60, le=86400 * 365, strict=True)
    enabled: StrictBool = False


class CoordinatorScheduleToggle(BaseModel):
    enabled: StrictBool


class CoordinatorScheduleEntry(BaseModel):
    id: int
    task_type: TaskType
    chat_id: int | None
    account_id: int | None
    enabled: bool
    interval_seconds: int | None
    next_run_at: datetime | None
    last_run_at: datetime | None

    @classmethod
    def from_record(cls, row: CoordinatorSchedule) -> "CoordinatorScheduleEntry":
        return cls(
            id=row.id, task_type=row.task_type, chat_id=row.chat_id, account_id=row.account_id, enabled=row.enabled,
            interval_seconds=row.interval_seconds,
            next_run_at=row.next_run_at.replace(tzinfo=timezone.utc) if row.next_run_at else None,
            last_run_at=row.last_run_at.replace(tzinfo=timezone.utc) if row.last_run_at else None,
        )


def classify_task_error(error: Exception) -> tuple[str, int | None]:
    if isinstance(error, MailingMaterialError):
        return error.category, None
    if isinstance(error, MailingAccountBlocked):
        return error.category, None
    if isinstance(error, (FloodWaitError, SlowModeWaitError)):
        return "rate_limit", max(1, error.seconds)
    if isinstance(error, DialogSyncError):
        if error.category == "rate_limit":
            return "rate_limit", max(1, error.retry_after or 1)
        if error.category in ("unauthorized", "timeout", "unavailable"):
            return error.category, None
    if isinstance(error, UnauthorizedError):
        return "unauthorized", None
    if isinstance(error, TimeoutError):
        return "timeout", None
    if isinstance(error, OSError):
        return "unavailable", None
    return "permanent", None


@dataclass
class BackgroundWorker:
    start: Callable[[], Awaitable[object]]
    stop: Callable[[], Awaitable[None]]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class AccountCoordinator:
    def __init__(self, *, parser_rate_control=False):
        self.parser_rate_control = parser_rate_control
        self.db_path = Path(__file__).resolve().parent / "data" / "coordinator.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.default_settings = {
            "enabled": False,
            "maxPostsPerGroupPerDay": 2,
            "preventDuplicates": True,
            "requireApproval": True,
            "task_concurrency": 2,
            "task_queue_limit": 100,
            "task_max_retries": 2,
        }
        self._workers: dict[str, BackgroundWorker] = {}
        self._dispatch_task: asyncio.Task | None = None
        self._dispatch_stop: asyncio.Event | None = None

        self.init_db()
        self.init_activity_log()

    @asynccontextmanager
    async def manage_background_workers(self, **workers: BackgroundWorker):
        if self._workers:
            raise RuntimeError("Coordinator background workers are already registered")
        self._workers = workers
        try:
            yield
        finally:
            failures = []
            try:
                for name in workers:
                    try:
                        await self.stop_background_worker(name)
                    except Exception as error:
                        failures.append(error)
            finally:
                self._workers = {}
            if failures:
                raise ExceptionGroup("Coordinator background shutdown failed", failures)

    async def start_background_worker(self, name: str) -> object:
        worker = self._workers[name]
        async with worker.lock:
            return await worker.start()

    async def stop_background_worker(self, name: str) -> None:
        worker = self._workers[name]
        async with worker.lock:
            await worker.stop()

    async def enqueue_task(
        self, db: AsyncSession, task_type: TaskType, priority: int | None = None, *,
        chat_id: int | None = None, dedupe_key: str | None = None,
    ) -> CoordinatorTask:
        if dedupe_key is not None and not 1 <= len(dedupe_key) <= 128:
            raise ValueError("Invalid coordinator task deduplication key")
        settings = await asyncio.to_thread(self.get_settings)
        try:
            task = await self._insert_task(
                db, task_type, priority, chat_id=chat_id, dedupe_key=dedupe_key, settings=settings,
            )
        except CoordinatorQueueFull:
            await db.rollback()
            raise
        await db.commit()
        return task

    async def _insert_task(
        self, db, task_type, priority, *, chat_id, dedupe_key, settings,
        schedule_id=None, target_account_id=None, publication_id=None,
    ) -> CoordinatorTask:
        if priority is None:
            priority = settings["task_priorities"].get(task_type, 0)
        active_count = select(func.count()).select_from(CoordinatorTask).where(
            CoordinatorTask.status.in_(("pending", "running")),
        ).scalar_subquery()
        statement = insert(CoordinatorTask).from_select(
            ["task_type", "priority", "status", "chat_id", "created_at", "dedupe_key", "schedule_id", "account_id", "targeted", "publication_id"],
            select(
                literal(task_type), literal(priority), literal("pending"), literal(chat_id),
                literal(datetime.now(timezone.utc).replace(tzinfo=None)), literal(dedupe_key),
                literal(schedule_id), literal(target_account_id), literal(target_account_id is not None),
                literal(publication_id),
            ).where(active_count < settings["task_queue_limit"]),
        )
        task = await db.scalar(statement.on_conflict_do_nothing(
            index_elements=[CoordinatorTask.task_type, CoordinatorTask.dedupe_key],
        ).returning(CoordinatorTask))
        if task is None and dedupe_key is not None:
            task = await db.scalar(select(CoordinatorTask).where(
                CoordinatorTask.task_type == task_type, CoordinatorTask.dedupe_key == dedupe_key,
            ))
        if task is None:
            raise CoordinatorQueueFull
        return task

    async def claim_task(
        self, db: AsyncSession, task_types: tuple[TaskType, ...] | None = None, *, lease_owner: str | None = None,
        settings: dict | None = None, parallel_verification: bool = False,
    ) -> CoordinatorTask | None:
        if settings is None:
            settings = await asyncio.to_thread(self.get_settings)
        instant = datetime.now(timezone.utc)
        now = instant.replace(tzinfo=None)
        working_accounts = await working_revisions(db, TelegramAccountWorkHours, instant)
        working_roles = await working_revisions(db, CoordinatorRoleWorkHours, instant)
        rights = TelegramAccountChat.rights
        source_access = (
            select(TelegramAccountChat.account_id)
            .join(TelegramChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id)
            .join(TelegramSourcePermission, TelegramSourcePermission.telegram_chat_id == TelegramChat.telegram_chat_id)
            .where(
                TelegramAccountChat.telegram_chat_id == CoordinatorTask.chat_id,
                TelegramAccountChat.account_id == TelegramAccount.id,
                TelegramAccountChat.active.is_(True),
                rights["can_read"].as_boolean().is_(True),
                TelegramSourcePermission.allowed.is_(True),
                or_(
                    and_(
                        CoordinatorTask.task_type.in_(("monitoring", "ai_analysis", "parser_read")),
                        TelegramChat.chat_type.in_(("channel", "group", "supergroup")),
                        TelegramSourcePermission.operation == CoordinatorTask.task_type,
                        or_(CoordinatorTask.task_type == "parser_read", CoordinatorTask.targeted.is_(True),
                            TelegramAccount.role == "monitoring"),
                    ),
                    and_(
                        CoordinatorTask.task_type == "publication",
                        TelegramSourcePermission.operation == "recruiting_publication",
                        or_(TelegramAccount.role == "recruiting", select(MailingSlot.plan_id).where(
                            MailingSlot.plan_id == CoordinatorTask.publication_id,
                        ).correlate(CoordinatorTask).exists()),
                        or_(
                            and_(TelegramChat.chat_type == "channel", rights["can_post"].as_boolean().is_(True)),
                            and_(
                                TelegramChat.chat_type.in_(("group", "supergroup")),
                                rights["can_send_text"].as_boolean().is_(True),
                            ),
                        ),
                    ),
                ),
            )
            .correlate(CoordinatorTask, TelegramAccount)
            .exists()
        )
        busy_task = aliased(CoordinatorTask)
        active_task = (
            select(busy_task.id)
            .where(busy_task.account_id == TelegramAccount.id, busy_task.status == "running")
            .correlate(TelegramAccount)
            .exists()
        )
        candidate_account = (
            select(TelegramAccount.id)
            .outerjoin(TelegramAccountAvailability)
            .outerjoin(TelegramAccountWorkHours, TelegramAccountWorkHours.account_id == TelegramAccount.id)
            .outerjoin(CoordinatorRoleWorkHours, CoordinatorRoleWorkHours.role == TelegramAccount.role)
            .where(
                TelegramAccount.enabled.is_(True),
                TelegramAccount.status == "connected",
                ~active_task,
                ~operation_running(TelegramAccount.id),
                ~account_restricted(TelegramAccount.id, now),
                ~operation_restricted(CoordinatorTask.chat_id, CoordinatorTask.task_type, now),
                or_(CoordinatorTask.task_type != "publication", ~antispam_blocked(TelegramAccount.id)),
                or_(
                    and_(CoordinatorTask.attempts == 0, CoordinatorTask.targeted.is_(False)),
                    CoordinatorTask.account_id == TelegramAccount.id,
                ),
                or_(TelegramAccountAvailability.account_id.is_(None), TelegramAccountAvailability.state == "available"),
                or_(
                    TelegramAccountWorkHours.revision.in_(working_accounts),
                    and_(
                        TelegramAccountWorkHours.account_id.is_(None),
                        or_(
                            CoordinatorRoleWorkHours.role.is_(None),
                            CoordinatorRoleWorkHours.revision.in_(working_roles),
                        ),
                    ),
                ),
                or_(
                    and_(CoordinatorTask.task_type == "sync", or_(
                        CoordinatorTask.targeted.is_(True), TelegramAccount.role.in_(("monitoring", "recruiting")),
                    )),
                    and_(CoordinatorTask.task_type == "group_search", select(GroupSearchRun.id).where(
                        GroupSearchRun.task_id == CoordinatorTask.id, GroupSearchRun.status == "running",
                        GroupSearchRun.account_id == TelegramAccount.id, CoordinatorTask.targeted.is_(True),
                    ).correlate(CoordinatorTask, TelegramAccount).exists()),
                    source_access,
                ),
                or_(CoordinatorTask.task_type != "parser_read", eligible_for_parser_task(CoordinatorTask, TelegramAccount)),
                or_(CoordinatorTask.task_type != "publication", mailing_account_allowed(now)),
                or_(CoordinatorTask.task_type != "publication", mailing_account_pace(now)),
            )
            .correlate(CoordinatorTask)
            .order_by(account_task_load(TelegramAccount.id, ("pending", "running")),
                      account_task_load(TelegramAccount.id, ("completed",)), TelegramAccount.id)
            .limit(1)
            .scalar_subquery()
        )
        verification = and_(CoordinatorTask.task_type == "group_search",
                            CoordinatorTask.module.is_("verification"))
        running = select(func.count()).select_from(CoordinatorTask).where(CoordinatorTask.status == "running")
        if parallel_verification:
            running = running.where(~verification)
        capacity = running.correlate(None).scalar_subquery() < settings["task_concurrency"]
        if parallel_verification:
            capacity = or_(capacity, verification)
        active_schedule = select(CoordinatorSchedule.id).where(
            CoordinatorSchedule.id == CoordinatorTask.schedule_id,
            or_(CoordinatorSchedule.enabled.is_(True), CoordinatorSchedule.interval_seconds.is_(None)),
        ).exists()
        exclusive_source_busy = select(busy_task.id).where(
            busy_task.task_type == CoordinatorTask.task_type, busy_task.status == "running",
            busy_task.chat_id == CoordinatorTask.chat_id,
        ).correlate(CoordinatorTask).exists()
        next_task = (
            select(CoordinatorTask.id, candidate_account.label("account_id"))
            .where(
                CoordinatorTask.status == "pending",
                or_(CoordinatorTask.available_at.is_(None), CoordinatorTask.available_at <= now),
                automation_allowed(),
                or_(and_(CoordinatorTask.schedule_id.is_(None), CoordinatorTask.targeted.is_(False)),
                    active_schedule, CoordinatorTask.task_type == "group_search"),
                or_(CoordinatorTask.task_type.not_in(("monitoring", "publication", "parser_read")), ~exclusive_source_busy),
                capacity,
                or_(CoordinatorTask.task_type != "publication", mailing_task_capacity()),
                candidate_account.is_not(None),
            )
        )
        if self.parser_rate_control:
            # A shared Telegram pause blocks parser claims, and parser tasks in flight stay
            # within what the shared rate serves inside their budget (verification included).
            limit = parser_capacity(await db.get(ParserRpcState, 0), now)
            in_flight = select(func.count()).select_from(busy_task).where(
                busy_task.status == "running", busy_task.task_type.in_(PARSER_TASKS),
            ).correlate(None).scalar_subquery()
            next_task = next_task.where(or_(
                CoordinatorTask.task_type.not_in(PARSER_TASKS), and_(dispatch_ready(now), in_flight < limit),
            ))
        if task_types is not None:
            next_task = next_task.where(CoordinatorTask.task_type.in_(task_types))
        if lease_owner is not None:
            next_task = next_task.where(select(CoordinatorDispatchLease.id).where(
                CoordinatorDispatchLease.id == 1, CoordinatorDispatchLease.owner == lease_owner,
            ).exists(), or_(
                CoordinatorTask.task_type != "publication",
                select(PublicationPlan.id).where(
                    PublicationPlan.id == CoordinatorTask.publication_id, PublicationPlan.status == "planned",
                    current_publication(now), mailing_plan_current(now), mailing_dispatch_allowed(),
                ).exists(),
            ))
        next_task = (
            next_task.order_by(CoordinatorTask.priority.desc(), CoordinatorTask.id)
            .limit(1).cte("next_task").prefix_with("MATERIALIZED", dialect="sqlite")
        )
        task = await db.scalar(
            update(CoordinatorTask)
            .where(CoordinatorTask.id == select(next_task.c.id).scalar_subquery(), CoordinatorTask.status == "pending")
            .values(
                status="running", started_at=now, attempts=CoordinatorTask.attempts + 1,
                account_id=select(next_task.c.account_id).scalar_subquery(),
            )
            .returning(CoordinatorTask)
        )
        await db.commit()
        return task

    async def finish_task(
        self, db: AsyncSession, task_id: int, *, attempt: int, success: bool,
    ) -> bool:
        if not success:
            return await self.fail_task(db, task_id, attempt=attempt, error=ValueError())
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        task = await db.scalar(
            update(CoordinatorTask)
            .where(
                CoordinatorTask.id == task_id, CoordinatorTask.status == "running",
                CoordinatorTask.attempts == attempt,
            )
            .values(
                status="completed", last_error=None,
                finished_at=now,
            )
            .returning(CoordinatorTask)
        )
        if task is not None:
            self._record_task_activity(db, task, now)
        await db.commit()
        return task is not None

    async def fail_task(self, db: AsyncSession, task_id: int, *, attempt: int, error: Exception) -> bool:
        if isinstance(error, ParserCoolingDown):
            task = await db.scalar(update(CoordinatorTask).where(
                CoordinatorTask.id == task_id, CoordinatorTask.status == "running", CoordinatorTask.attempts == attempt,
            ).values(status="pending", available_at=error.until, started_at=None,
                     attempts=CoordinatorTask.attempts - 1).returning(CoordinatorTask))
            await db.commit()
            return task is not None
        category, retry_after = classify_task_error(error)
        settings = await asyncio.to_thread(self.get_settings)
        retry = category in ("timeout", "unavailable", "rate_limit") and attempt <= settings["task_max_retries"]
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        delay = retry_after if retry_after is not None else min(60, 2 ** min(attempt, 6))
        available_at = now + timedelta(seconds=delay)
        campaign_rate_limit = isinstance(error, (FloodWaitError, SlowModeWaitError))
        retry_campaign = select(MailingSlot.plan_id).join(PublicationPlan).join(
            MailingRun, MailingRun.id == MailingSlot.run_id,
        ).where(
            MailingSlot.plan_id == CoordinatorTask.publication_id, PublicationPlan.status == "processing",
            MailingSlot.expires_at >= available_at, MailingRun.status.in_(("running", "paused")),
        ).correlate(CoordinatorTask).exists()
        can_retry = and_(literal(retry), or_(
            CoordinatorTask.task_type.in_(RESTARTABLE_TASK_TYPES),
            and_(literal(campaign_rate_limit), retry_campaign),
        ))
        scoped_account_wait = (isinstance(error, FloodWaitError)
                               or isinstance(error, DialogSyncError) and error.scope == "account")
        can_retry = or_(can_retry, and_(literal(scoped_account_wait and category == "rate_limit"),
                                       CoordinatorTask.task_type == "group_search",
                                       CoordinatorTask.account_id.is_not(None)))
        failed = await db.scalar(
            update(CoordinatorTask)
            .where(
                CoordinatorTask.id == task_id, CoordinatorTask.status == "running",
                CoordinatorTask.attempts == attempt,
            )
            .values(
                status=case((can_retry, "pending"), else_="failed"), last_error=category,
                available_at=case((can_retry, available_at),
                                  (and_(literal(category == "rate_limit"), CoordinatorTask.task_type == "group_search"),
                                   available_at)), finished_at=case((~can_retry, now)),
            )
            .returning(CoordinatorTask)
        )
        if failed is not None:
            if campaign_rate_limit and failed.publication_id is not None and await db.get(MailingSlot, failed.publication_id):
                failed.last_error = "slow_mode" if isinstance(error, SlowModeWaitError) else "flood_wait"
                retrying = failed.status == "pending"
                await db.execute(update(PublicationPlan).where(
                    PublicationPlan.id == failed.publication_id, PublicationPlan.status == "processing",
                ).values(status="planned" if retrying else "failed", finished_at=None if retrying else now))
                await finish_mailing_runs(db, now, plan_id=failed.publication_id)
            self._record_task_activity(db, failed, now)
        if failed is not None and category == "rate_limit":
            await self.record_restriction(db, failed, error, now, available_at)
        if failed is not None and isinstance(error, MailingAccountBlocked) and error.hold and failed.account_id:
            # Обмеження акаунта зупиняє всі його операції до повторної перевірки; інші акаунти не підміняють його.
            retry_at = now + error.hold
            restriction = insert(CoordinatorRestriction).values(
                scope="account", subject_id=failed.account_id, operation="", retry_at=retry_at,
                reason=error.category, task_id=failed.id,
            )
            await db.execute(restriction.on_conflict_do_update(
                index_elements=["scope", "subject_id", "operation"],
                set_={"retry_at": retry_at, "reason": error.category, "task_id": failed.id, "recovered_at": None},
                where=or_(CoordinatorRestriction.retry_at < retry_at, CoordinatorRestriction.recovered_at.is_not(None)),
            ))
            # Та сама відмова Telegram стає антиспам-статусом акаунта, який бачать усі модулі.
            await record_publication_block(db, failed.account_id, error.category, now)
        await db.commit()
        return failed is not None

    @staticmethod
    async def record_restriction(db, task, error, now, retry_at):
        if isinstance(error, SlowModeWaitError) and task.chat_id is not None:
            scope, subject, operation, reason = "chat_operation", task.chat_id, task.task_type, "slow_mode"
        elif task.account_id is not None and (isinstance(error, FloodWaitError)
                or isinstance(error, DialogSyncError) and error.scope == "account"):
            scope, subject, operation, reason = "account", task.account_id, "", "rate_limit"
        else:
            pause = insert(CoordinatorControl).values(id=1, pause_reason="rate_limit", paused_until=retry_at)
            await db.execute(pause.on_conflict_do_update(
                index_elements=[CoordinatorControl.id],
                set_={"paused_until": func.max(func.coalesce(CoordinatorControl.paused_until, now),
                                              pause.excluded.paused_until)},
            ))
            return
        restriction = insert(CoordinatorRestriction).values(
            scope=scope, subject_id=subject, operation=operation, retry_at=retry_at, reason=reason, task_id=task.id,
        )
        await db.execute(restriction.on_conflict_do_update(
            index_elements=["scope", "subject_id", "operation"],
            set_={"retry_at": retry_at, "reason": reason, "task_id": task.id, "recovered_at": None},
            where=CoordinatorRestriction.retry_at < retry_at,
        ))

    async def recover_account(self, sessions):
        instant = datetime.now(timezone.utc).replace(tzinfo=None)
        running = aliased(CoordinatorTask)
        async with sessions() as db:
            row = (await db.execute(select(
                CoordinatorRestriction.subject_id, CoordinatorRestriction.retry_at, TelegramAccount.phone,
                CoordinatorTask.task_type,
            ).join(TelegramAccount, TelegramAccount.id == CoordinatorRestriction.subject_id)
            .outerjoin(CoordinatorTask, CoordinatorTask.id == CoordinatorRestriction.task_id).where(
                CoordinatorRestriction.scope == "account", CoordinatorRestriction.recovered_at.is_(None),
                CoordinatorRestriction.retry_at <= instant, TelegramAccount.enabled.is_(True),
                CoordinatorRestriction.reason.not_in(MANUAL_RECOVERY),
                TelegramAccount.status == "connected", automation_allowed(),
                or_(CoordinatorTask.task_type.is_(None), CoordinatorTask.task_type.not_in(PARSER_TASKS),
                    dispatch_ready(instant)) if self.parser_rate_control else literal(True),
                ~select(running.id).where(running.account_id == TelegramAccount.id,
                                          running.status == "running").exists(),
            ).order_by(CoordinatorRestriction.retry_at, TelegramAccount.id).limit(1))).first()
        if row is None:
            return
        account_id, deadline, phone, kind = row
        parser_recovery = self.parser_rate_control and kind in PARSER_TASKS
        result = None
        delay = 60
        try:
            async with asyncio.timeout(45 if parser_recovery else 15):
                if parser_recovery:
                    with parser_load_scope(sessions, account_id, "recovery", budget=40):
                        result = await check_telegram_account(phone)
                else:
                    result = await check_telegram_account(phone)
        except ParserCoolingDown as error:
            # Keep the restriction and retry once the shared pacing allows a request.
            pause = (error.until - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()
            delay = max(5, ceil(pause))
        except (DialogSyncError, FloodWaitError) as error:
            delay = max(delay, getattr(error, "retry_after", None) or getattr(error, "seconds", 0))
        except UnauthorizedError:
            result = {"connected": False}
        except Exception:
            logger.warning("Не вдалося перевірити доступність акаунта після обмеження")
        instant = datetime.now(timezone.utc).replace(tzinfo=None)
        async with sessions() as db:
            fields = {"retry_at": instant + timedelta(seconds=delay)} if result is None else {"recovered_at": instant}
            updated = await db.scalar(update(CoordinatorRestriction).where(
                CoordinatorRestriction.scope == "account", CoordinatorRestriction.subject_id == account_id,
                CoordinatorRestriction.retry_at == deadline, CoordinatorRestriction.recovered_at.is_(None),
                select(TelegramAccount.id).where(TelegramAccount.id == account_id,
                    TelegramAccount.phone == phone, TelegramAccount.enabled.is_(True)).exists(),
            ).values(**fields).returning(CoordinatorRestriction.subject_id))
            if updated is not None and result is not None:
                available = result["connected"]
                availability = insert(TelegramAccountAvailability).values(
                    account_id=account_id, state="available" if available else "unauthorized",
                    checked_at=instant, last_success_at=instant if available else None,
                )
                await db.execute(availability.on_conflict_do_update(
                    index_elements=[TelegramAccountAvailability.account_id],
                    set_={"state": availability.excluded.state, "checked_at": instant,
                          "last_success_at": func.coalesce(availability.excluded.last_success_at,
                                                           TelegramAccountAvailability.last_success_at)},
                    where=TelegramAccountAvailability.checked_at <= instant,
                ))
            await db.commit()

    def _record_task_activity(self, db: AsyncSession, task: CoordinatorTask, now: datetime) -> None:
        duration_ms = max(0, int((now - (task.started_at or now)).total_seconds() * 1000))
        db.add(CoordinatorTaskActivity(
            task_id=task.id, attempt=task.attempts, task_type=task.task_type, account_id=task.account_id,
            status="retry" if task.status == "pending" else task.status,
            error_category=task.last_error, occurred_at=now, duration_ms=duration_ms,
        ))

    async def task_activity(self, db: AsyncSession, limit: int) -> list[TaskActivityEntry]:
        rows = await db.scalars(
            select(CoordinatorTaskActivity).order_by(
                CoordinatorTaskActivity.occurred_at.desc(), CoordinatorTaskActivity.task_id.desc(),
            ).limit(limit)
        )
        return [
            TaskActivityEntry(
                task_id=row.task_id, attempt=row.attempt, task_type=row.task_type, account_id=row.account_id,
                status=row.status, error_category=row.error_category,
                occurred_at=row.occurred_at.replace(tzinfo=timezone.utc), duration_ms=row.duration_ms,
            )
            for row in rows
        ]

    @property
    def dispatch_running(self) -> bool:
        return self._dispatch_task is not None and not self._dispatch_task.done()

    async def start_dispatch(
        self, sessions: async_sessionmaker, handlers: dict[TaskType, TaskHandler], *, prepare=None,
        parallel_verification: bool = False,
    ) -> bool:
        if self.dispatch_running:
            return False
        owner = uuid4().hex
        async with sessions() as db:
            if self.parser_rate_control:
                await seed_existing_cooldown(db, datetime.now(timezone.utc).replace(tzinfo=None))
                await db.commit()
            await self._acquire_dispatch(db, owner)
        stop = asyncio.Event()
        self._dispatch_stop = stop
        self._dispatch_task = asyncio.create_task(
            self._dispatch(sessions, handlers, stop, owner, prepare, parallel_verification=parallel_verification),
        )
        return True

    async def _acquire_dispatch(self, db: AsyncSession, owner: str) -> None:
        settings = await asyncio.to_thread(self.get_settings)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        statement = insert(CoordinatorDispatchLease).values(id=1, owner=owner, heartbeat_at=now)
        acquired = await db.scalar(statement.on_conflict_do_update(
            index_elements=[CoordinatorDispatchLease.id],
            set_={"owner": owner, "heartbeat_at": now},
            where=CoordinatorDispatchLease.heartbeat_at <= now - timedelta(seconds=DISPATCH_LEASE_SECONDS),
        ).returning(CoordinatorDispatchLease.id))
        if acquired is None:
            await db.rollback()
            raise CoordinatorAlreadyRunning
        interrupted = await db.scalars(select(CoordinatorTask).where(CoordinatorTask.status == "running"))
        for task in interrupted:
            retry = task.task_type in RESTARTABLE_TASK_TYPES and task.attempts <= settings["task_max_retries"]
            task.status = "pending" if retry else "failed"
            task.last_error = "interrupted"
            task.finished_at = None if retry else now
            task.available_at = now if retry else None
            self._record_task_activity(db, task, now)
            if task.publication_id is not None:
                await db.execute(update(PublicationPlan).where(
                    PublicationPlan.id == task.publication_id, PublicationPlan.status.in_(("planned", "processing")),
                ).values(
                    status=case((PublicationPlan.status == "processing", "review"), else_="failed"),
                    finished_at=now,
                ))
        orphaned_parser_tasks = await db.scalars(select(CoordinatorTask).where(
            CoordinatorTask.task_type == "group_search",
            CoordinatorTask.module.in_(("native", "verification", "bot")),
            CoordinatorTask.status == "pending", CoordinatorTask.last_error == "interrupted",
            ~select(GroupSearchRun.id).where(
                GroupSearchRun.task_id == CoordinatorTask.id, GroupSearchRun.status.in_(("running", "paused")),
            ).exists(),
        ))
        for task in orphaned_parser_tasks:
            task.status, task.last_error, task.finished_at = "failed", "parser_stopped", now
        await finish_mailing_runs(db, now)
        await db.commit()

    async def stop_dispatch(self) -> None:
        if self._dispatch_task is None:
            return
        self._dispatch_stop.set()
        try:
            await asyncio.shield(self._dispatch_task)
        finally:
            if self._dispatch_task.done():
                self._dispatch_task = None
                self._dispatch_stop = None

    async def _dispatch(self, sessions, handlers, stop, owner: str, prepare=None, *, parallel_verification=False) -> None:
        active = set()
        verification_tasks = set()
        recovery = None
        loop = asyncio.get_running_loop()
        scheduled_types = tuple(kind for kind in handlers if kind not in ("publication", "parser_read", "group_search"))
        heartbeat = loop.time()
        last_cleanup = heartbeat - 3600
        try:
            while not stop.is_set():
                try:
                    if loop.time() - heartbeat >= DISPATCH_HEARTBEAT_SECONDS:
                        async with sessions() as db:
                            lease = await db.scalar(update(CoordinatorDispatchLease).where(
                                CoordinatorDispatchLease.id == 1, CoordinatorDispatchLease.owner == owner,
                            ).values(
                                heartbeat_at=datetime.now(timezone.utc).replace(tzinfo=None),
                            ).returning(CoordinatorDispatchLease.id))
                            if lease is not None and loop.time() - last_cleanup >= 3600:
                                cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=180)
                                await db.execute(delete(CoordinatorTaskActivity).where(
                                    CoordinatorTaskActivity.occurred_at < cutoff,
                                ))
                                last_cleanup = loop.time()
                            await db.commit()
                        if lease is None:
                            break
                        heartbeat = loop.time()
                    async with sessions() as db:
                        settings = await asyncio.to_thread(self.get_settings)
                        slots = max(0, settings["task_concurrency"] - len(active - verification_tasks))
                        for _ in range(slots):
                            if stop.is_set() or not await self.schedule_due_task(
                                db, scheduled_types, lease_owner=owner, settings=settings,
                            ):
                                break
                    if prepare is not None and not stop.is_set():
                        async with sessions() as db:
                            if not self.parser_rate_control or await db.scalar(select(
                                dispatch_ready(datetime.now(timezone.utc).replace(tzinfo=None)),
                            )):
                                await prepare(db, settings, slots)
                    if not stop.is_set() and (recovery is None or recovery.done()):
                        if recovery is not None:
                            await self._collect_tasks((recovery,))
                        recovery = asyncio.create_task(self.recover_account(sessions))
                    if "publication" in handlers:
                        async with sessions() as db:
                            await self.schedule_due_publication(db, owner)
                    while not stop.is_set() and (parallel_verification or len(active) < settings["task_concurrency"]):
                        async with sessions() as db:
                            task = await self.claim_task(db, task_types=tuple(handlers), lease_owner=owner,
                                                         settings=settings, parallel_verification=parallel_verification)
                        if task is None:
                            break
                        worker = asyncio.create_task(self._execute_task(sessions, handlers[task.task_type], task, owner))
                        active.add(worker)
                        if parallel_verification and task.task_type == "group_search" and task.module == "verification":
                            verification_tasks.add(worker)
                except Exception:
                    logger.warning("Coordinator could not claim a task")

                if active:
                    done, active = await asyncio.wait(active, timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
                    verification_tasks.difference_update(done)
                    await self._collect_tasks(done)
                else:
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=0.5)
                    except TimeoutError:
                        pass
        finally:
            pending = [*active, *((recovery,) if recovery is not None else ())]
            if pending:
                # Shutdown grace: unfinished tasks are cancelled and requeued as interrupted on the
                # next start, so the process exits before the supervisor kills it with the lease held.
                _, unfinished = await asyncio.wait(pending, timeout=SHUTDOWN_GRACE_SECONDS)
                for task in unfinished:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            async with sessions() as db:
                await db.execute(delete(CoordinatorDispatchLease).where(
                    CoordinatorDispatchLease.id == 1, CoordinatorDispatchLease.owner == owner,
                ))
                await db.commit()

    async def _collect_tasks(self, tasks) -> None:
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        if any(isinstance(outcome, Exception) for outcome in outcomes):
            logger.warning("Coordinator could not persist a task outcome")

    async def _execute_task(self, sessions, handler, task: CoordinatorTask, owner: str) -> None:
        async with sessions() as db:
            if not await db.scalar(select(CoordinatorDispatchLease.id).where(
                CoordinatorDispatchLease.id == 1, CoordinatorDispatchLease.owner == owner,
            )):
                return
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if not await db.scalar(select(and_(
                automation_allowed(), ~account_restricted(task.account_id, now),
                ~operation_restricted(task.chat_id, task.task_type, now),
                or_(literal(task.task_type != "publication"), ~antispam_blocked(task.account_id)),
            ))):
                await db.execute(update(CoordinatorTask).where(
                    CoordinatorTask.id == task.id, CoordinatorTask.status == "running",
                    CoordinatorTask.attempts == task.attempts,
                ).values(status="pending", started_at=None, attempts=task.attempts - 1))
                await db.commit()
                return
            try:
                lane = task.module or task.task_type
                budget = task_budget(lane).total_seconds()
                async with asyncio.timeout(budget + 15):
                    if self.parser_rate_control and task.task_type in PARSER_TASKS:
                        with parser_load_scope(sessions, task.account_id, lane, budget=budget):
                            await handler(db, task)
                    else:
                        await handler(db, task)
            except Exception as error:
                await db.rollback()
                if task.task_type == "group_search" and sqlite_busy(error):
                    error = TimeoutError("Temporary SQLite lock")
                await self._persist_task_result(db, task, error)
            else:
                await self._persist_task_result(db, task)

    async def _persist_task_result(self, db, task, error=None):
        attempts = 3 if task.task_type == "group_search" else 1
        for attempt in range(attempts):
            try:
                if error is None:
                    await self.finish_task(db, task.id, attempt=task.attempts, success=True)
                else:
                    await self.fail_task(db, task.id, attempt=task.attempts, error=error)
                return
            except Exception as failure:
                if attempt + 1 == attempts or not sqlite_busy(failure):
                    raise
                await db.rollback()
                await asyncio.sleep(.2 * (2 ** attempt))

    async def pause_dispatch(self, db: AsyncSession) -> None:
        await db.execute(insert(CoordinatorControl).values(id=1, pause_reason="manual").on_conflict_do_update(
            index_elements=[CoordinatorControl.id], set_={"pause_reason": "manual"},
        ))
        await db.commit()

    async def resume_dispatch(self, db: AsyncSession) -> bool:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await db.execute(delete(CoordinatorControl).where(
            CoordinatorControl.id == 1,
            or_(CoordinatorControl.paused_until.is_(None), CoordinatorControl.paused_until <= now),
        ))
        still_paused = await db.get(CoordinatorControl, 1)
        await db.commit()
        return still_paused is None

    async def task_stats(self, db: AsyncSession) -> dict[str, int]:
        rows = await db.execute(select(CoordinatorTask.status, func.count()).group_by(CoordinatorTask.status))
        return {"pending": 0, "running": 0, "completed": 0, "failed": 0, **dict(rows.all())}

    async def task_list(self, db: AsyncSession, status: TaskStatus | None, limit: int, offset: int) -> list[CoordinatorTaskEntry]:
        statement = select(CoordinatorTask).order_by(CoordinatorTask.id.desc()).limit(limit).offset(offset)
        if status is not None:
            statement = statement.where(CoordinatorTask.status == status)
        rows = await db.scalars(statement)
        return [
            CoordinatorTaskEntry(
                id=row.id, task_type=row.task_type, status=row.status, priority=row.priority,
                account_id=row.account_id, chat_id=row.chat_id, attempts=row.attempts, last_error=row.last_error,
                created_at=row.created_at.replace(tzinfo=timezone.utc),
                started_at=row.started_at.replace(tzinfo=timezone.utc) if row.started_at else None,
                finished_at=row.finished_at.replace(tzinfo=timezone.utc) if row.finished_at else None,
            )
            for row in rows
        ]

    async def schedule_due_task(
        self, db: AsyncSession, task_types: tuple[TaskType, ...], *, lease_owner: str | None = None,
        settings: dict | None = None,
    ) -> bool:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        schedule = CoordinatorSchedule
        operation = case(
            (schedule.task_type == "publication", "recruiting_publication"), else_=schedule.task_type,
        )
        source_allowed = select(TelegramSourcePermission.telegram_chat_id).where(
            TelegramSourcePermission.telegram_chat_id == schedule.chat_id,
            TelegramSourcePermission.operation == operation,
            TelegramSourcePermission.allowed.is_(True),
        ).exists()
        target_available = select(TelegramAccount.id).where(
            TelegramAccount.id == schedule.account_id, TelegramAccount.enabled.is_(True),
            TelegramAccount.status == "connected",
        ).exists()
        outstanding_task = select(CoordinatorTask.id).where(
            CoordinatorTask.schedule_id == schedule.id, CoordinatorTask.status.in_(("pending", "running")),
        ).exists()
        eligible = (
            schedule.enabled.is_(True),
            schedule.task_type.in_(task_types),
            schedule.next_run_at <= now,
            automation_allowed(),
            or_(schedule.task_type == "sync", source_allowed),
            or_(schedule.account_id.is_(None), target_available),
            ~outstanding_task,
        )
        if lease_owner is not None:
            eligible += (select(CoordinatorDispatchLease.id).where(
                CoordinatorDispatchLease.id == 1, CoordinatorDispatchLease.owner == lease_owner,
            ).exists(),)
        due = (await db.execute(
            select(schedule.id, schedule.task_type, schedule.chat_id, schedule.next_run_at,
                   schedule.interval_seconds, schedule.account_id)
            .where(*eligible).order_by(schedule.next_run_at, schedule.id).limit(1)
        )).one_or_none()
        await db.rollback()
        if due is None:
            return False

        next_run = None
        if due.interval_seconds:
            elapsed = (now - due.next_run_at).total_seconds()
            periods = 1 + int(elapsed // due.interval_seconds)
            next_run = due.next_run_at + timedelta(seconds=periods * due.interval_seconds)
        if settings is None:
            settings = await asyncio.to_thread(self.get_settings)
        reserved = await db.scalar(
            update(schedule).where(
                schedule.id == due.id, schedule.next_run_at == due.next_run_at, *eligible,
            ).values(
                next_run_at=next_run, last_run_at=now, enabled=next_run is not None,
            ).returning(schedule.id)
        )
        if reserved is None:
            await db.rollback()
            return False
        try:
            await self._insert_task(
                db, due.task_type, None, chat_id=due.chat_id,
                dedupe_key=f"schedule:{due.id}:{due.next_run_at.isoformat()}", settings=settings,
                schedule_id=due.id, target_account_id=due.account_id,
            )
        except CoordinatorQueueFull:
            await db.rollback()
            return False
        await db.commit()
        return True

    async def schedule_due_publication(self, db: AsyncSession, owner: str) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        assignment_enabled = (
            automation_allowed(),
            select(CoordinatorDispatchLease.id).where(
                CoordinatorDispatchLease.id == 1, CoordinatorDispatchLease.owner == owner,
            ).exists(),
        )
        invalid_plans = (
            PublicationPlan.status == "planned", PublicationPlan.scheduled_at <= now,
            ~and_(current_publication(now), mailing_plan_current(now)),
            # Призупинений запуск зберігає невиконані публікації до відновлення оператором.
            ~mailing_plan_paused(), *assignment_enabled,
        )
        invalid_ids = list(await db.scalars(select(PublicationPlan.id).where(*invalid_plans)))
        if invalid_ids:
            await db.execute(update(PublicationPlan).where(*invalid_plans).values(status="failed", finished_at=now))
            # Спроби надсилання не було: причина відрізняє пропущену публікацію від невдалої спроби.
            await db.execute(update(MailingSlot).where(
                MailingSlot.plan_id.in_(invalid_ids), MailingSlot.failure_reason.is_(None),
            ).values(failure_reason=case((MailingSlot.expires_at < now, "not_sent_expired"),
                                         else_="not_sent_invalid")))
        matching_plan = select(PublicationPlan.id).where(
            PublicationPlan.id == CoordinatorTask.publication_id, PublicationPlan.status == "planned",
        ).exists()
        invalid_tasks = (
            CoordinatorTask.status == "pending", CoordinatorTask.publication_id.is_not(None),
            ~matching_plan, *assignment_enabled,
        )
        if await db.scalar(select(CoordinatorTask.id).where(*invalid_tasks).limit(1)) is not None:
            await db.execute(update(CoordinatorTask).where(*invalid_tasks).values(
                status="failed", last_error="publication_invalid", finished_at=now,
            ))
        existing_task = select(CoordinatorTask.id).where(CoordinatorTask.publication_id == PublicationPlan.id).exists()
        due = (await db.execute(select(PublicationPlan.id, PublicationPlan.chat_id).where(
            PublicationPlan.status == "planned", PublicationPlan.scheduled_at <= now,
            current_publication(now), mailing_plan_current(now), mailing_dispatch_allowed(), ~existing_task, *assignment_enabled,
        ).order_by(PublicationPlan.scheduled_at, PublicationPlan.id).limit(1))).one_or_none()
        if due is not None:
            settings = await asyncio.to_thread(self.get_settings)
            try:
                await self._insert_task(
                    db, "publication", None, chat_id=due.chat_id, publication_id=due.id,
                    dedupe_key=f"publication:{due.id}", settings=settings,
                )
            except CoordinatorQueueFull:
                pass
        await finish_mailing_runs(db, now)
        await db.commit()

    def init_db(self):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS coordinator_settings (
                    id INTEGER PRIMARY KEY,
                    settings TEXT NOT NULL
                )
            """)
            
            conn.execute("""
                CREATE TABLE IF NOT EXISTS coordinator_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    assigned_account_id INTEGER,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                )
            """)


    def init_activity_log(self):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS coordinator_activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER,
                    group_id INTEGER,
                    action_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    details TEXT
                )
            """)


    def _load_settings(self, conn):
        row = conn.execute("SELECT settings FROM coordinator_settings WHERE id = 1").fetchone()
        saved = json.loads(row[0]) if row else {}
        return {
            **self.default_settings, **saved,
            "task_priorities": {**DEFAULT_TASK_PRIORITIES, **saved.get("task_priorities", {})},
        }

    def get_settings(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            return self._load_settings(conn)

    def update_settings(self, new_settings):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._load_settings(conn)
            settings = {
                **current, **new_settings,
                "task_priorities": {**current["task_priorities"], **new_settings.get("task_priorities", {})},
            }
            conn.execute("""
                INSERT INTO coordinator_settings (id, settings)
                VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET settings = excluded.settings
            """, (json.dumps(settings),))

        return settings

    def log_activity(
        self,
        action_type,
        status,
        account_id=None,
        group_id=None,
        details=None
    ):
        allowed_statuses = {
            "pending",
            "success",
            "error",
            "skipped"
        }

        if status not in allowed_statuses:
            raise ValueError("Некоректний статус операції")

        created_at = datetime.now(timezone.utc).isoformat()

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            cursor = conn.execute(
                """
                INSERT INTO coordinator_activity (
                    account_id,
                    group_id,
                    action_type,
                    status,
                    created_at,
                    details
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    group_id,
                    action_type,
                    status,
                    created_at,
                    details
                )
            )

            activity_id = cursor.lastrowid
            if activity_id % 100 == 0:
                conn.execute("DELETE FROM coordinator_activity WHERE id <= ?", (activity_id - 10_000,))

        return {
            "id": activity_id,
            "account_id": account_id,
            "group_id": group_id,
            "action_type": action_type,
            "status": status,
            "created_at": created_at,
            "details": details
        }


    def get_active_groups(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row

            rows = conn.execute("""
                SELECT
                    id,
                    username,
                    assigned_account_id,
                    enabled,
                    created_at
                FROM coordinator_groups
                WHERE enabled = 1
                ORDER BY id DESC
            """).fetchall()

        return [
            dict(row)
            for row in rows
        ]


    def get_status(self):
        settings = self.get_settings()

        return {
            "enabled": settings["enabled"],
            "accounts_assigned": 0,
            "groups_assigned": 0,
            "pending_approvals": 0,
            "last_activity": None,
            "background_workers": list(self._workers),
            "checked_at": datetime.now(timezone.utc).isoformat()
        }


account_coordinator = AccountCoordinator(parser_rate_control=True)

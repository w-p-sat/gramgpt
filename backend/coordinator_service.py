
import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Literal

from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from pydantic import BaseModel
from telethon.errors import FloodWaitError, UnauthorizedError

from models import (
    CoordinatorControl, CoordinatorTask, CoordinatorTaskActivity, TelegramAccount, TelegramAccountAvailability,
    TelegramAccountChat, TelegramChat, TelegramSourcePermission,
)
from telegram_service import DialogSyncError


TaskType = Literal["monitoring", "inbound", "sync", "publication", "ai_analysis"]
DEFAULT_TASK_PRIORITIES = {
    "monitoring": 0, "inbound": 0, "sync": 0, "publication": 0, "ai_analysis": 0,
}


class CoordinatorQueueFull(Exception):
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


def classify_task_error(error: Exception) -> tuple[str, int | None]:
    if isinstance(error, FloodWaitError):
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
    def __init__(self):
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
        if priority is None:
            priority = settings["task_priorities"][task_type]
        active_count = select(func.count()).select_from(CoordinatorTask).where(
            CoordinatorTask.status.in_(("pending", "running")),
        ).scalar_subquery()
        statement = insert(CoordinatorTask).from_select(
            ["task_type", "priority", "status", "chat_id", "created_at", "dedupe_key"],
            select(
                literal(task_type), literal(priority), literal("pending"), literal(chat_id),
                literal(datetime.now(timezone.utc).replace(tzinfo=None)), literal(dedupe_key),
            ).where(active_count < settings["task_queue_limit"]),
        )
        task = await db.scalar(statement.on_conflict_do_nothing(
            index_elements=[CoordinatorTask.task_type, CoordinatorTask.dedupe_key],
        ).returning(CoordinatorTask))
        if task is None and dedupe_key is not None:
            task = await db.scalar(select(CoordinatorTask).where(
                CoordinatorTask.task_type == task_type, CoordinatorTask.dedupe_key == dedupe_key,
            ))
        await db.commit()
        if task is None:
            raise CoordinatorQueueFull
        return task

    async def claim_task(self, db: AsyncSession) -> CoordinatorTask | None:
        settings = await asyncio.to_thread(self.get_settings)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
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
                        CoordinatorTask.task_type.in_(("monitoring", "ai_analysis")),
                        TelegramSourcePermission.operation == CoordinatorTask.task_type,
                        TelegramAccount.role == "monitoring",
                    ),
                    and_(
                        CoordinatorTask.task_type == "publication",
                        TelegramSourcePermission.operation == "recruiting_publication",
                        TelegramAccount.role == "recruiting",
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
            .where(
                TelegramAccount.enabled.is_(True),
                TelegramAccount.status == "connected",
                ~active_task,
                or_(CoordinatorTask.attempts == 0, CoordinatorTask.account_id == TelegramAccount.id),
                or_(TelegramAccountAvailability.account_id.is_(None), TelegramAccountAvailability.state == "available"),
                or_(
                    and_(CoordinatorTask.task_type == "sync", TelegramAccount.role.in_(("monitoring", "recruiting"))),
                    source_access,
                ),
            )
            .correlate(CoordinatorTask)
            .order_by(TelegramAccount.id)
            .limit(1)
            .scalar_subquery()
        )
        running_count = select(func.count()).select_from(CoordinatorTask).where(
            CoordinatorTask.status == "running",
        ).correlate(None).scalar_subquery()
        next_task = (
            select(CoordinatorTask.id, candidate_account.label("account_id"))
            .where(
                CoordinatorTask.status == "pending",
                or_(CoordinatorTask.available_at.is_(None), CoordinatorTask.available_at <= now),
                ~select(CoordinatorControl.id).where(CoordinatorControl.id == 1).exists(),
                running_count < settings["task_concurrency"],
                candidate_account.is_not(None),
            )
            .order_by(CoordinatorTask.priority.desc(), CoordinatorTask.id)
            .limit(1)
            .cte("next_task")
            .prefix_with("MATERIALIZED", dialect="sqlite")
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
        category, retry_after = classify_task_error(error)
        settings = await asyncio.to_thread(self.get_settings)
        retry = category in ("timeout", "unavailable", "rate_limit") and attempt <= settings["task_max_retries"]
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        delay = retry_after if retry_after is not None else min(60, 2 ** min(attempt, 6))
        available_at = now + timedelta(seconds=delay)
        failed = await db.scalar(
            update(CoordinatorTask)
            .where(
                CoordinatorTask.id == task_id, CoordinatorTask.status == "running",
                CoordinatorTask.attempts == attempt,
            )
            .values(
                status="pending" if retry else "failed", last_error=category,
                available_at=available_at if retry else None, finished_at=None if retry else now,
            )
            .returning(CoordinatorTask)
        )
        if failed is not None:
            self._record_task_activity(db, failed, now)
        if failed is not None and category == "rate_limit":
            pause = insert(CoordinatorControl).values(id=1, pause_reason=category, paused_until=available_at)
            await db.execute(pause.on_conflict_do_update(
                index_elements=[CoordinatorControl.id],
                set_={
                    "pause_reason": category,
                    "paused_until": func.max(func.coalesce(CoordinatorControl.paused_until, now), pause.excluded.paused_until),
                },
            ))
        await db.commit()
        return failed is not None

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

        with sqlite3.connect(self.db_path) as conn:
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


account_coordinator = AccountCoordinator()

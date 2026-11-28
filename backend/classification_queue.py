import asyncio
import math
import time
from collections.abc import Collection
from datetime import datetime, timezone

from sqlalchemy import and_, delete, func, literal, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ai_service import MODEL, GeminiError, generate_comment
from automation_control import automation_allowed
from classification_service import classify_and_store, message_text_hash, run_gemini_with_timeout
from database import AsyncSessionLocal
from gemini_metrics import record_gemini_usage
from models import (
    ClassificationJob, ClassificationJobError, CommentDraft, CoordinatorControl, MonitorAISettings,
    MonitoredPost, NeuroAutomationSettings, TelegramSourcePermission,
)


def catalog_analysis_gate(job):
    source_allowed = select(TelegramSourcePermission.telegram_chat_id).where(
        TelegramSourcePermission.telegram_chat_id == job.chat_id,
        TelegramSourcePermission.operation == "ai_analysis",
        TelegramSourcePermission.allowed.is_(True),
    ).correlate(job).exists()
    auto_enabled = select(MonitorAISettings.id).where(
        MonitorAISettings.id == 1, MonitorAISettings.enabled.is_(True),
    ).exists()
    unpaused = ~select(CoordinatorControl.id).where(CoordinatorControl.id == 1).exists()
    return or_(job.catalog_permission_required.is_(False), and_(source_allowed, auto_enabled, unpaused))


class ClassificationQueue:
    """Run one queue owner per SQLite database with multiple local workers."""

    def __init__(
        self,
        allowed_chat_ids: Collection[int],
        *,
        sessions: async_sessionmaker = AsyncSessionLocal,
        concurrency: int = 2,
        timeout: float = 30,
        max_attempts: int = 3,
        retry_delay: float = 5,
        poll_interval: float = 0.5,
        classify=None,
    ):
        if concurrency < 1 or max_attempts < 1:
            raise ValueError("concurrency and max_attempts must be positive")
        if not all(math.isfinite(value) and value > 0 for value in (timeout, poll_interval)):
            raise ValueError("timeout and poll_interval must be finite and positive")
        if not math.isfinite(retry_delay) or retry_delay < 0:
            raise ValueError("retry_delay must be finite and non-negative")

        self.allowed_chat_ids = frozenset(allowed_chat_ids)
        self.sessions = sessions
        self.concurrency = concurrency
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.retry_delay = retry_delay
        self.poll_interval = poll_interval
        self._classify = classify
        self._workers: list[asyncio.Task] = []
        self._control = asyncio.Lock()
        self._claim_lock = asyncio.Lock()
        self._stopping = asyncio.Event()
        self._paused = False
        self._catalog_only = False
        self.catalog_dispatch_enabled = False
        self.automation_gate_required = False

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def running(self) -> bool:
        return any(not worker.done() for worker in self._workers)

    async def _has_pause(self, db: AsyncSession, chat_ids: Collection[int]) -> bool:
        return bool(await db.scalar(
            select(ClassificationJob.id).where(
                ClassificationJob.chat_id.in_(chat_ids),
                ClassificationJob.status == "pending",
                ClassificationJob.last_error == "rate_limit",
            ).limit(1)
        ))

    async def restore_pause(self) -> None:
        async with self._control, self._claim_lock, self.sessions() as db:
            self._paused = await self._has_pause(db, self.allowed_chat_ids)

    async def set_allowed_chat_ids(self, chat_ids: Collection[int], *, db: AsyncSession) -> None:
        async with self._control, self._claim_lock:
            paused = await self._has_pause(db, chat_ids)
            await db.commit()
            self.allowed_chat_ids = frozenset(chat_ids)
            self._paused = paused

    async def enqueue(
        self, chat_id: int, message_id: int, post_text: str, *,
        db: AsyncSession | None = None, revision: str | None = None, catalog_permission_required: bool = False,
    ) -> int:
        if db is not None:
            return await self._enqueue(db, chat_id, message_id, post_text, revision, catalog_permission_required)
        async with self.sessions() as session:
            job_id = await self._enqueue(session, chat_id, message_id, post_text, revision, catalog_permission_required)
            await session.commit()
            return job_id

    async def _enqueue(
        self, db: AsyncSession, chat_id: int, message_id: int,
        post_text: str, revision: str | None, catalog_permission_required: bool,
    ) -> int:
        if chat_id not in self.allowed_chat_ids:
            raise PermissionError("Message source is not allowed for classification")
        if message_id <= 0 or not post_text.strip():
            raise ValueError("A positive message ID and non-empty text are required")

        text_hash = message_text_hash(post_text)
        if revision is not None:
            text_hash = message_text_hash(f"{text_hash}:{revision}")
        await db.execute(
            insert(ClassificationJob).values(
                chat_id=chat_id, message_id=message_id, text_hash=text_hash,
                post_text=post_text, status="pending", catalog_permission_required=catalog_permission_required,
            ).on_conflict_do_nothing(
                index_elements=["chat_id", "message_id", "text_hash"],
            )
        )
        return (await db.execute(
            select(ClassificationJob.id).where(
                ClassificationJob.chat_id == chat_id,
                ClassificationJob.message_id == message_id,
                ClassificationJob.text_hash == text_hash,
            )
        )).scalar_one()

    async def start(self, *, catalog_only: bool = False) -> None:
        async with self._control:
            self._catalog_only = catalog_only
            if self.running:
                return
            if self._workers:
                await asyncio.gather(*self._workers, return_exceptions=True)
                self._workers.clear()
            async with self.sessions() as db:
                await db.execute(
                    update(ClassificationJob).where(
                        ClassificationJob.chat_id.in_(self.allowed_chat_ids),
                        ClassificationJob.status == "processing",
                    ).values(
                        status="pending", available_at=0,
                        attempts=func.max(ClassificationJob.attempts - 1, 0),
                    )
                )
                self._paused = await self._has_pause(db, self.allowed_chat_ids)
                await db.commit()
            self._stopping.clear()
            self._workers = [asyncio.create_task(self._run()) for _ in range(self.concurrency)]

    async def stop(self) -> None:
        async with self._control:
            self._stopping.set()
            try:
                results = await asyncio.gather(*self._workers, return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
            finally:
                self._workers.clear()

    async def resume(self) -> None:
        async with self._control, self._claim_lock, self.sessions() as db:
            await db.execute(
                update(ClassificationJob).where(
                    ClassificationJob.chat_id.in_(self.allowed_chat_ids),
                    ClassificationJob.status == "pending",
                    ClassificationJob.last_error == "rate_limit",
                ).values(last_error=None, available_at=0)
            )
            await db.commit()
            self._paused = False

    async def _claim(self) -> ClassificationJob | None:
        async with self._claim_lock:
            if self._paused or self._stopping.is_set():
                return None
            older = aliased(ClassificationJob)
            earlier_revision = select(older.id).where(
                older.chat_id == ClassificationJob.chat_id,
                older.message_id == ClassificationJob.message_id,
                older.id < ClassificationJob.id,
                older.status.in_(("pending", "processing")),
                catalog_analysis_gate(older),
            ).correlate(ClassificationJob)
            if not self.catalog_dispatch_enabled:
                earlier_revision = earlier_revision.where(older.catalog_permission_required.is_(False))
            next_id = select(ClassificationJob.id).where(
                ClassificationJob.chat_id.in_(self.allowed_chat_ids),
                ClassificationJob.status == "pending",
                ClassificationJob.available_at <= time.time(),
                catalog_analysis_gate(ClassificationJob),
                ~earlier_revision.exists(),
            )
            if self._catalog_only:
                next_id = next_id.where(ClassificationJob.catalog_permission_required.is_(True))
            if not self.catalog_dispatch_enabled:
                next_id = next_id.where(ClassificationJob.catalog_permission_required.is_(False))
            if self.automation_gate_required:
                next_id = next_id.where(automation_allowed())
            next_id = next_id.order_by(ClassificationJob.id).limit(1).scalar_subquery()
            async with self.sessions() as db:
                result = await db.execute(
                    update(ClassificationJob).where(
                        ClassificationJob.id == next_id,
                        ClassificationJob.status == "pending",
                    ).values(
                        status="processing",
                        attempts=ClassificationJob.attempts + 1,
                    ).returning(ClassificationJob)
                )
                job = result.scalar_one_or_none()
                if job is not None:
                    db.expunge(job)
                await db.commit()
                return job

    async def _finish(self, job: ClassificationJob, category: str | None) -> None:
        attempts = job.attempts
        available_at = 0
        if category is None:
            status = "completed"
        elif category == "rate_limit":
            status = "pending"
            attempts -= 1
        elif category in ("timeout", "unavailable") and attempts < self.max_attempts:
            status = "pending"
            available_at = time.time() + self.retry_delay
        else:
            status = "failed"

        async with self.sessions() as db:
            await db.execute(
                update(ClassificationJob).where(ClassificationJob.id == job.id).values(
                    status=status, attempts=attempts,
                    last_error=category, available_at=available_at,
                )
            )
            if category is not None:
                event = ClassificationJobError(
                    job_id=job.id, category=category, status=status, attempt=job.attempts,
                    occurred_at=datetime.now(timezone.utc).replace(tzinfo=None),
                )
                db.add(event)
                await db.flush()
                if event.id % 100 == 0:
                    await db.execute(delete(ClassificationJobError).where(ClassificationJobError.id <= event.id - 10_000))
            await db.commit()

    async def _process(self, job: ClassificationJob) -> None:
        try:
            async with self.sessions() as db:
                gate = select(ClassificationJob.id).where(ClassificationJob.id == job.id)
                if job.catalog_permission_required:
                    gate = gate.where(catalog_analysis_gate(ClassificationJob))
                if self.automation_gate_required:
                    gate = gate.where(automation_allowed())
                dispatch_blocked = job.catalog_permission_required and (
                    not self.catalog_dispatch_enabled or job.chat_id not in self.allowed_chat_ids
                )
                if dispatch_blocked or (
                    (job.catalog_permission_required or self.automation_gate_required) and not await db.scalar(gate)
                ):
                    await db.execute(update(ClassificationJob).where(ClassificationJob.id == job.id).values(
                        status="pending", attempts=func.max(ClassificationJob.attempts - 1, 0),
                    ))
                    await db.commit()
                    return
                if job.attempts > 1:
                    record_gemini_usage(MODEL, retries=1)
                controls = await db.get(NeuroAutomationSettings, 1)
                instruction = controls.analysis_instruction if controls is not None else ""
                classification = await (self._classify or classify_and_store)(
                    db, job.chat_id, job.message_id, job.post_text, timeout=self.timeout, analysis_instruction=instruction,
                )
                if job.catalog_permission_required and classification.is_job_seeker:
                    await self._create_comment_draft(db, job)
        except GeminiError as error:
            if error.category == "rate_limit":
                async with self._claim_lock:
                    await self._finish(job, error.category)
                    self._paused = self._paused or job.chat_id in self.allowed_chat_ids
                return
            await self._finish(job, error.category)
        else:
            await self._finish(job, None)

    async def _create_comment_draft(self, db: AsyncSession, job: ClassificationJob) -> None:
        allowed_ids = func.json_each(MonitorAISettings.allowed_chat_ids).table_valued("value")
        opted_in = (
            select(MonitorAISettings.id)
            .join(allowed_ids, allowed_ids.c.value == job.chat_id)
            .where(MonitorAISettings.id == 1, MonitorAISettings.enabled.is_(True))
            .exists()
        )
        source = (
            select(NeuroAutomationSettings.draft_text, NeuroAutomationSettings.draft_use_gemini)
            .select_from(MonitoredPost)
            .join(NeuroAutomationSettings, NeuroAutomationSettings.id == 1)
            .join(ClassificationJob, ClassificationJob.id == job.id)
            .where(
                MonitoredPost.telegram_chat_id == job.chat_id, MonitoredPost.post_id == job.message_id,
                MonitoredPost.text == job.post_text, NeuroAutomationSettings.draft_enabled.is_(True),
                catalog_analysis_gate(ClassificationJob), automation_allowed(), opted_in,
                ~select(CommentDraft.id).where(
                    CommentDraft.channel_id == MonitoredPost.channel_id,
                    CommentDraft.post_id == MonitoredPost.post_id,
                ).correlate(MonitoredPost).exists(),
            )
            .order_by(MonitoredPost.id)
            .limit(1)
        )
        settings = (await db.execute(source)).one_or_none()
        if settings is None:
            return
        template, use_gemini = settings
        draft = template
        if use_gemini:
            await db.rollback()
            draft = await run_gemini_with_timeout(
                generate_comment, job.post_text, self.timeout, prompt_type="question",
                custom_prompt=(
                    "Підготуй коротку чернетку відповіді на добровільне звернення про пошук роботи. "
                    "Уточни умови, потрібні кандидату. Не пропонуй конкретні вакансії, "
                    "не проси контактні чи інші персональні дані. "
                    f"Побажання до чернетки: {template}"
                ),
            )
        current_source = source.where(
            NeuroAutomationSettings.draft_use_gemini == use_gemini,
            NeuroAutomationSettings.draft_text == template,
        ).with_only_columns(MonitoredPost.channel_id, MonitoredPost.post_id, literal(draft), literal("draft"))
        statement = insert(CommentDraft).from_select(
            ["channel_id", "post_id", "text", "status"], current_source,
        )
        await db.execute(statement.on_conflict_do_nothing(index_elements=[CommentDraft.channel_id, CommentDraft.post_id]))
        await db.commit()

    async def _run(self) -> None:
        while not self._stopping.is_set():
            job = await self._claim()
            if job is not None:
                await self._process(job)
                continue
            try:
                await asyncio.wait_for(self._stopping.wait(), self.poll_interval)
            except TimeoutError:
                pass

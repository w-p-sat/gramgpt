import asyncio
from datetime import timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert

from automation_control import automation_allowed
from classification_queue import ClassificationQueue, catalog_analysis_gate
from coordinator_service import account_coordinator
from models import (
    ClassificationJob, ClassificationJobError, ClassificationQueueSettings,
    MonitorAISettings, MonitoredPost, NeuroAutomationSettings, TelegramSourcePermission,
)


router = APIRouter(prefix="/api/classification-queue", tags=["classification queue"])
SETTINGS_ID = 1
JOB_STATUSES = ("pending", "processing", "completed", "failed")
ERROR_CATEGORIES = frozenset({
    "authorization", "empty_response", "invalid_classification", "invalid_json",
    "rate_limit", "request_failed", "timeout", "unavailable", "unexpected_error",
})


class QueueSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    concurrency: int = Field(ge=1, le=32)
    timeout: float = Field(gt=0, le=300, allow_inf_nan=False)
    max_retries: int = Field(ge=0, le=20)


class NeuroSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    analysis_instruction: str = Field(default="", max_length=1000)
    draft_enabled: bool = False
    draft_use_gemini: bool = False
    draft_text: str = Field(default="Дякую за повідомлення. Які умови роботи для вас пріоритетні?",
                            min_length=1, max_length=1000)


class AutoAnalysisSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = False
    allowed_chat_ids: list[Annotated[int, Field(ge=-(2**63), le=2**63 - 1)]] = Field(
        default_factory=list, max_length=100,
    )

    @field_validator("allowed_chat_ids")
    @classmethod
    def validate_chat_ids(cls, chat_ids: list[int]) -> list[int]:
        if 0 in chat_ids:
            raise ValueError("Chat IDs must be nonzero")
        return sorted(set(chat_ids))


class QueueControl:
    def __init__(self, queue: ClassificationQueue):
        self.queue = queue
        self.queue.automation_gate_required = True
        self.lock = asyncio.Lock()
        self.auto_analysis = AutoAnalysisSettings()
        self._coordinator_started = False

    async def start(self) -> None:
        async with self.lock:
            async with self.queue.sessions() as db:
                if not await db.scalar(select(automation_allowed())):
                    raise HTTPException(status_code=409, detail="Автоматизацію вимкнено або призупинено")
            await self.queue.start()
            self.queue.catalog_dispatch_enabled = True
            self._coordinator_started = False

    async def stop(self) -> None:
        async with self.lock:
            await self.queue.stop()
            self._coordinator_started = False

    async def stop_for_coordinator(self) -> None:
        async with self.lock:
            self.queue.catalog_dispatch_enabled = False
            if self._coordinator_started:
                await self.queue.stop()
                self._coordinator_started = False

    async def enable_coordinator_analysis(self) -> None:
        async with self.lock:
            self.queue.catalog_dispatch_enabled = True
            if self.queue.running or not self.auto_analysis.enabled:
                return
            async with self.queue.sessions() as db:
                pending = await db.scalar(select(ClassificationJob.id).where(
                    ClassificationJob.catalog_permission_required.is_(True),
                    ClassificationJob.chat_id.in_(self.auto_analysis.allowed_chat_ids),
                    ClassificationJob.status.in_(("pending", "processing")),
                    catalog_analysis_gate(ClassificationJob),
                    automation_allowed(),
                ).limit(1))
            if pending is not None:
                await self.queue.start(catalog_only=True)
                self._coordinator_started = True

    async def load(self) -> None:
        async with self.queue.sessions() as db:
            saved = await db.get(ClassificationQueueSettings, SETTINGS_ID)
            if saved is not None:
                self.apply_settings(QueueSettings.model_validate(saved, from_attributes=True))
            auto_analysis = await db.get(MonitorAISettings, SETTINGS_ID)
            if auto_analysis is not None:
                self.auto_analysis = AutoAnalysisSettings.model_validate(auto_analysis, from_attributes=True)
                await self.queue.set_allowed_chat_ids(self.auto_analysis.allowed_chat_ids, db=db)
        if auto_analysis is None:
            await self.queue.restore_pause()

    async def enqueue_monitored_post(
        self, db: AsyncSession, chat_id: int, message_id: int, text: str, revision: str | None,
    ) -> None:
        settings = self.auto_analysis
        if not settings.enabled or chat_id not in settings.allowed_chat_ids:
            return
        permission = await db.get(TelegramSourcePermission, (chat_id, "ai_analysis"))
        if permission is not None and permission.allowed:
            await self.queue.enqueue(
                chat_id, message_id, text, db=db, revision=revision, catalog_permission_required=True,
            )

    async def enqueue_catalog_posts(self, db: AsyncSession, chat_id: int) -> None:
        async with self.lock:
            settings = self.auto_analysis
            if not self.queue.catalog_dispatch_enabled or not settings.enabled or chat_id not in settings.allowed_chat_ids:
                return
            if not await db.scalar(select(automation_allowed())):
                return
            permission = await db.get(TelegramSourcePermission, (chat_id, "ai_analysis"))
            if permission is None or not permission.allowed:
                return
            already_requested = select(ClassificationJob.id).where(
                ClassificationJob.chat_id == chat_id,
                ClassificationJob.message_id == MonitoredPost.post_id,
                ClassificationJob.post_text == MonitoredPost.text,
            ).correlate(MonitoredPost).exists()
            posts = (await db.execute(
                select(MonitoredPost.post_id, MonitoredPost.text)
                .where(MonitoredPost.telegram_chat_id == chat_id, func.length(func.trim(MonitoredPost.text)) > 0, ~already_requested)
                .order_by(MonitoredPost.id).limit(50)
            )).all()
            for post in posts:
                if post.text.strip():
                    await self.queue.enqueue(
                        chat_id, post.post_id, post.text, db=db, catalog_permission_required=True,
                    )
            await db.commit()
            if not self.queue.running:
                await self.queue.start(catalog_only=True)
                self._coordinator_started = True

    async def update_auto_analysis(self, settings: AutoAnalysisSettings) -> None:
        async with self.lock:
            async with self.queue.sessions() as db:
                saved = await db.get(MonitorAISettings, SETTINGS_ID)
                if saved is None:
                    db.add(MonitorAISettings(id=SETTINGS_ID, **settings.model_dump()))
                else:
                    saved.enabled = settings.enabled
                    saved.allowed_chat_ids = settings.allowed_chat_ids
                await self.queue.set_allowed_chat_ids(settings.allowed_chat_ids, db=db)
            self.auto_analysis = settings
            if not settings.enabled and self._coordinator_started:
                await self.queue.stop()
                self._coordinator_started = False

    def apply_settings(self, settings: QueueSettings) -> None:
        self.queue.concurrency = settings.concurrency
        self.queue.timeout = settings.timeout
        self.queue.max_attempts = settings.max_retries + 1

    def status(self) -> dict:
        return {
            "running": self.queue.running,
            "paused": self.queue.paused,
            "settings": QueueSettings(
                concurrency=self.queue.concurrency,
                timeout=self.queue.timeout,
                max_retries=self.queue.max_attempts - 1,
            ),
        }

    async def update_settings(self, settings: QueueSettings) -> None:
        async with self.lock:
            running = self.queue.running
            if running:
                await self.queue.stop()
            try:
                async with self.queue.sessions() as db:
                    saved = await db.get(ClassificationQueueSettings, SETTINGS_ID)
                    if saved is None:
                        db.add(ClassificationQueueSettings(id=SETTINGS_ID, **settings.model_dump()))
                    else:
                        saved.concurrency = settings.concurrency
                        saved.timeout = settings.timeout
                        saved.max_retries = settings.max_retries
                    await db.commit()
                self.apply_settings(settings)
            finally:
                if running:
                    await self.queue.start(catalog_only=self._coordinator_started)


def get_control(request: Request) -> QueueControl:
    return request.app.state.classification_queue


Control = Annotated[QueueControl, Depends(get_control)]


@router.get("/neuro-settings")
async def get_neuro_settings(control: Control) -> NeuroSettings:
    async with control.queue.sessions() as db:
        saved = await db.get(NeuroAutomationSettings, SETTINGS_ID)
        return NeuroSettings.model_validate(saved, from_attributes=True) if saved is not None else NeuroSettings()


@router.put("/neuro-settings")
async def save_neuro_settings(settings: NeuroSettings, control: Control) -> NeuroSettings:
    values = settings.model_dump()
    async with control.queue.sessions() as db:
        statement = insert(NeuroAutomationSettings).values(id=SETTINGS_ID, **values)
        await db.execute(statement.on_conflict_do_update(index_elements=[NeuroAutomationSettings.id], set_=values))
        await db.commit()
    return settings


@router.get("/auto-analysis")
async def get_auto_analysis(control: Control) -> AutoAnalysisSettings:
    async with control.lock:
        return control.auto_analysis


@router.put("/auto-analysis")
async def update_auto_analysis(settings: AutoAnalysisSettings, control: Control) -> AutoAnalysisSettings:
    await control.update_auto_analysis(settings)
    return settings


@router.post("/start")
async def start_queue(control: Control):
    await account_coordinator.start_background_worker("classification")
    return control.status()


@router.post("/stop")
async def stop_queue(control: Control):
    await account_coordinator.stop_background_worker("classification")
    return control.status()


@router.post("/resume")
async def resume_queue(control: Control):
    async with control.lock:
        await control.queue.resume()
        return control.status()


@router.get("/status")
async def queue_status(control: Control):
    async with control.lock:
        return control.status()


@router.get("/counts")
async def queue_counts(control: Control):
    async with control.queue.sessions() as db:
        rows = await db.execute(
            select(ClassificationJob.status, func.count()).group_by(ClassificationJob.status)
        )
        return dict.fromkeys(JOB_STATUSES, 0) | dict(rows.all())


@router.get("/errors")
async def queue_errors(control: Control, limit: Annotated[int, Query(ge=1, le=100)] = 20):
    async with control.queue.sessions() as db:
        errors = await db.scalars(
            select(ClassificationJobError)
            .order_by(ClassificationJobError.occurred_at.desc(), ClassificationJobError.id.desc())
            .limit(limit)
        )
        return [
            {
                "category": error.category if error.category in ERROR_CATEGORIES else "unknown",
                "status": error.status if error.status in JOB_STATUSES else "unknown",
                "attempt": error.attempt,
                "occurred_at": error.occurred_at.replace(tzinfo=timezone.utc),
            }
            for error in errors
        ]


@router.put("/settings")
async def update_queue_settings(settings: QueueSettings, control: Control):
    await control.update_settings(settings)
    return settings

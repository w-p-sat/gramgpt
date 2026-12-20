import asyncio
import logging
import json
from pathlib import Path
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Depends, HTTPException, Query, Request, Response
from automation_control import AutomationSwitch, account_restricted, automation_allowed, coordinator_pause_condition, emergency_stop, get_automation, reset_emergency, set_automation
from parser_telegram_load import close_parser_clients
from coordinator_service import (
    DISPATCH_LEASE_SECONDS, BackgroundWorker, CoordinatorAlreadyRunning, CoordinatorScheduleEntry, CoordinatorScheduleRequest, CoordinatorScheduleToggle,
    CoordinatorTaskEntry, TaskActivityEntry, TaskStatus, TaskType, account_coordinator,
)
from ai_service import (
    GeminiError,
    JobRequestClassification,
    classify_job_request,
    generate_comment,
)
from fastapi.middleware.cors import CORSMiddleware
from idempotency import IdempotencyMiddleware
from pydantic import BaseModel, Field, StrictBool, model_validator
from sqlalchemy import String, and_, case, cast, delete, func, literal, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from database import init_db, close_db, AsyncSessionLocal
from classification_queue import ClassificationQueue
from classification_queue_api import QueueControl, router as classification_queue_router
from parser_api import parser_router
from group_discovery_api import group_discovery_router
from group_discovery_service import GroupDiscovery
from parser_catalog_sources import auto_refresh
from parser_source_api import router as parser_source_router, worker as parser_source_worker
from parser_insights import insights_router, parser_health_worker
from mailing_groups import publication_check_worker
from mailing_preparation import preparation_worker
from parser_web_api import router as parser_web_router, worker as parser_web_worker
from parser_source_registry import REGISTRY as PARSER_SOURCES_DB
from parser_web_search import WEB_DB as PARSER_WEB_DB
from mailing_api import mailing_router
from account_antispam import account_status_router
from account_dashboard import account_dashboard_router, account_rows
from account_folders import account_folders_router
from account_operations import OperationRunner, recover_operations
from account_profiles import account_profiles_router
from message_authors import message_authors_router
from priming import priming_router
from priming_batch import priming_batch_router
from account_profile_sync import profile_sync_router
import messenger_models  # noqa: F401 — таблиці модуля «Повідомлення» для init_db
from messenger_api import messenger_router
from runtime_version import runtime_status
from parser_service import ParserService
from classification_service import classify_and_store, message_text_hash
from chat_sync_service import (
    AccountChatSnapshot, CatalogChat, ChatSyncConflict, SYNC_ROLES,
    SourceImportRequest, SourceImportResult, SourceOperation, SourcePermissionUpdate,
    get_chat_catalog, get_chat_snapshot, get_source_references, import_source_references,
    set_source_permission, sync_account_chats,
)
from monitor_service import allowed_monitor_channels, channel_monitor
from models import (
    CoordinatorControl, CoordinatorDispatchPreference, CoordinatorRoleWorkHours, CoordinatorSchedule, CoordinatorTask,
    TelegramAccount, TelegramAccountAvailability,
    TelegramAccountWorkHours,
    TelegramChat, NeuroPreset, TelegramChannel,
    MonitoredPost, CommentDraft, MessageClassification,
)
from telethon.errors import AuthKeyUnregisteredError, UnauthorizedError, UserDeactivatedBanError
from schemas import (
    AccountEnabledUpdate, AccountRole, AccountRoleState, AccountRoleUpdate,
    BulkAccountRoleUpdate, TelegramAccountCreate,
)
from comment_service import get_post_comments
from work_hours import WorkHours, save_work_hours
from vacancy_api import vacancy_router
from publication_templates_api import publication_templates_router
from publication_drafts_api import publication_drafts_router
from publication_sources_api import publication_sources_router
from publication_plans_api import publication_plans_router
from publication_service import run_publication_task
from candidate_inquiries_api import candidate_inquiries_router
from candidate_store import initialize_candidates, local_candidate_access
from candidate_analysis_api import candidate_analysis_router
from candidate_replies_api import candidate_replies_router
from analytics_stats import account_metrics, dashboard_metrics, source_metrics
from analytics_reports import ReportPeriod, period_report, report_csv
from gemini_metrics import GeminiUsageTracker, gemini_usage_metrics, set_gemini_usage_tracker


from telegram_service import (
    send_login_code,
    complete_login,
    complete_password_login,
    get_channel_posts,
    check_telegram_account,
    DialogSyncError,
    normalize_phone,
)



@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    discovery = GroupDiscovery(account_coordinator)
    async with AsyncSessionLocal() as db:
        await initialize_candidates(db)
        await discovery.recover(db)
    await account_status_api.startup(AsyncSessionLocal)
    # Перервані операції не відновлюються автоматично: їх звіряє та продовжує оператор.
    await recover_operations(AsyncSessionLocal)
    control = QueueControl(ClassificationQueue(allowed_chat_ids=(), sessions=AsyncSessionLocal))
    parsers = ParserService(account_coordinator)
    app.state.classification_queue = control
    usage = GeminiUsageTracker(AsyncSessionLocal)
    app.state.gemini_usage = usage
    set_gemini_usage_tracker(usage)

    async def start_monitor_worker():
        return channel_monitor.start()

    async def stop_monitor_worker():
        await channel_monitor.stop()

    async def synchronize_task(db: AsyncSession, task: CoordinatorTask):
        account = await db.get(TelegramAccount, task.account_id)
        availability = await db.get(TelegramAccountAvailability, task.account_id)
        if (
            account is None or not account.enabled or account.status != "connected"
            or (not task.targeted and account.role not in SYNC_ROLES)
            or (availability is not None and availability.state != "available")
        ):
            raise ValueError("Account is unavailable")
        if task.schedule_id is not None:
            schedule = await db.get(CoordinatorSchedule, task.schedule_id)
            if schedule is None or (schedule.interval_seconds is not None and not schedule.enabled):
                raise ValueError("Synchronization schedule is disabled")
        await sync_account_chats(db, account)

    async def start_dispatch_worker():
        async def prepare(db, settings, slots):
            await discovery.prepare(db, settings, None, verification_only=True)
            await parsers.prepare(db, settings, slots)
            await discovery.prepare(db, settings, slots, verification_only=False)

        started = await account_coordinator.start_dispatch(
            AsyncSessionLocal, {
                "sync": synchronize_task, "monitoring": monitor_source_task,
                "ai_analysis": analyze_source_task, "publication": run_publication_task,
                "parser_read": parsers.read_task, "group_search": discovery.search_task,
            },
            prepare=prepare, parallel_verification=True,
        )
        try:
            await control.enable_coordinator_analysis()
        except Exception:
            if started:
                await account_coordinator.stop_dispatch()
            raise
        return started

    async def monitor_source_task(db: AsyncSession, task: CoordinatorTask):
        await channel_monitor.monitor_task(db, task)
        await control.enqueue_catalog_posts(db, task.chat_id)

    async def analyze_source_task(db: AsyncSession, task: CoordinatorTask):
        await control.enqueue_catalog_posts(db, task.chat_id)

    async def stop_dispatch_worker():
        control.queue.catalog_dispatch_enabled = False
        try:
            await account_coordinator.stop_dispatch()
        finally:
            await control.stop_for_coordinator()

    try:
        load_monitor_settings()
        await control.load()
        channel_monitor.enqueue_classification = control.enqueue_monitored_post
        async with auto_refresh(), parser_source_worker(AsyncSessionLocal), parser_web_worker(
            AsyncSessionLocal,
        ), account_coordinator.manage_background_workers(
            monitoring=BackgroundWorker(start_monitor_worker, stop_monitor_worker),
            classification=BackgroundWorker(control.start, control.stop),
            coordinator=BackgroundWorker(start_dispatch_worker, stop_dispatch_worker),
        ):
            async def autostart_allowed():
                async with AsyncSessionLocal() as db:
                    preferred = await db.get(CoordinatorDispatchPreference, 1)
                    return bool(preferred and preferred.enabled and
                                await db.scalar(select(automation_allowed(allow_paused=True))))

            async def start_after_stale_lease():
                # A previous process killed during shutdown keeps the dispatch lease until it expires.
                for _ in range(DISPATCH_LEASE_SECONDS // 10 + 3):
                    await asyncio.sleep(10)
                    if account_coordinator.dispatch_running or not await autostart_allowed():
                        return
                    try:
                        await account_coordinator.start_background_worker("coordinator")
                        return
                    except CoordinatorAlreadyRunning:
                        continue
                logging.getLogger(__name__).warning("Координатор не запущено: оренду диспетчера утримує інший процес")

            delayed_start = None
            if await autostart_allowed():
                try:
                    await account_coordinator.start_background_worker("coordinator")
                except CoordinatorAlreadyRunning:
                    delayed_start = asyncio.create_task(start_after_stale_lease())
            # «Повідомлення»: фоновий цикл лише перевіряє налаштування; автосинхронізація типово вимкнена.
            messenger_api.sync.start_worker()
            try:
                async with parser_health_worker(AsyncSessionLocal, account_coordinator, autostart_allowed,
                                                PARSER_WEB_DB), publication_check_worker(AsyncSessionLocal), \
                        preparation_worker(AsyncSessionLocal):
                    yield
            finally:
                if delayed_start is not None:
                    delayed_start.cancel()
    finally:
        await messenger_api.sync.stop_worker()
        channel_monitor.enqueue_classification = None
        set_gemini_usage_tracker(None)
        await account_status_api.shutdown()
        await operations_runner.close()
        try:
            await close_parser_clients()
            await usage.close()
        finally:
            await close_db()


app = FastAPI(
    title="GramGPT API",
    description="Personal Telegram Management Platform",
    version="1.0.0",
    lifespan=lifespan
)
app.include_router(classification_queue_router)


# Додається до CORS, щоб повторені відповіді теж отримували CORS-заголовки.
app.add_middleware(IdempotencyMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class LoginCodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=20)

class CommentsRequest(BaseModel):
    channel: str
    post_id: int

class LoginPasswordRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)

class NeuroPresetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    settings: dict

class NeuroPresetUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    settings: dict

async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


app.include_router(vacancy_router(get_db))
app.include_router(parser_router(get_db))
app.include_router(group_discovery_router(get_db, get_settings=account_coordinator.get_settings))
app.include_router(insights_router(get_db, PARSER_WEB_DB, account_coordinator, PARSER_SOURCES_DB))
app.include_router(parser_source_router(sessions=lambda: AsyncSessionLocal()))
app.include_router(parser_web_router(sessions=lambda: AsyncSessionLocal(),
                                     dispatch_ready=lambda: account_coordinator.dispatch_running))
app.include_router(mailing_router(get_db))
app.include_router(account_dashboard_router(get_db, monitor=channel_monitor))
account_status_api = account_status_router(get_db)
app.include_router(account_status_api)
app.include_router(account_folders_router(get_db))
# Фабрика сесій шукається під час виклику: тести підміняють main.AsyncSessionLocal тимчасовою SQLite.
operations_runner = OperationRunner(lambda: AsyncSessionLocal())
app.include_router(account_profiles_router(get_db, operations_runner))
app.include_router(message_authors_router(get_db, operations_runner))
app.include_router(priming_router(get_db, operations_runner))
app.include_router(priming_batch_router(get_db, operations_runner))
app.include_router(profile_sync_router(lambda: AsyncSessionLocal()))
# Фабрика сесій шукається під час виклику: тести підміняють main.AsyncSessionLocal тимчасовою SQLite.
messenger_api = messenger_router(lambda: AsyncSessionLocal())
app.include_router(messenger_api)
app.include_router(publication_templates_router(get_db))
app.include_router(publication_drafts_router(get_db))
app.include_router(publication_sources_router(get_db))
app.include_router(publication_plans_router(get_db))
app.include_router(candidate_inquiries_router(get_db))
app.include_router(candidate_analysis_router(get_db))
app.include_router(candidate_replies_router(get_db))


async def get_account(account_id: int, db: AsyncSession):
    result = await db.execute(
        select(TelegramAccount).where(TelegramAccount.id == account_id)
    )
    account = result.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    return account


def require_enabled_account(account: TelegramAccount) -> None:
    if not account.enabled:
        raise HTTPException(status_code=409, detail="Telegram account is disabled")


async def require_unrestricted_account(account_id: int, db: AsyncSession) -> None:
    """Обмеження Telegram (SpamBlock, FloodWait тощо) діє і для ручних запитів читання."""
    if await db.scalar(select(account_restricted(account_id, datetime.now(timezone.utc).replace(tzinfo=None)))):
        raise HTTPException(409, "Акаунт обмежено Telegram: дочекайтеся завершення обмеження")


@app.get("/")
async def root():
    return {
        "app": "GramGPT",
        "status": "online",
        "message": "GramGPT API is running"
    }


@app.get("/api/health")
async def health():
    # code_stale: процес сервера виконує старіший код, ніж у робочій теці (потрібен перезапуск GramGPT).
    return {"status": "healthy", **runtime_status()}


def report_timezone(zone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(status_code=422, detail="Невідомий часовий пояс") from None


@app.get("/api/dashboard")
async def dashboard(
    zone_name: str = Query(default="UTC", alias="timezone", max_length=64), db: AsyncSession = Depends(get_db),
):
    return await dashboard_metrics(db, report_timezone(zone_name))


@app.get("/api/analytics/accounts")
async def get_account_metrics(db: AsyncSession = Depends(get_db)):
    return await account_metrics(db)


@app.get("/api/analytics/sources", dependencies=[Depends(local_candidate_access)])
async def get_source_metrics(db: AsyncSession = Depends(get_db)):
    return await source_metrics(db)


@app.get("/api/analytics/gemini")
async def get_gemini_metrics(request: Request, db: AsyncSession = Depends(get_db)):
    await request.app.state.gemini_usage.flush()
    return await gemini_usage_metrics(db)


@app.get("/api/analytics/reports", dependencies=[Depends(local_candidate_access)])
async def get_analytics_report(
    period: ReportPeriod = "day", anchor: date | None = Query(default=None, alias="date"),
    zone_name: str = Query(default="UTC", alias="timezone", max_length=64),
    export_format: Literal["json", "csv"] = Query(default="json", alias="format"),
    db: AsyncSession = Depends(get_db),
):
    try:
        data = await period_report(db, report_timezone(zone_name), period, anchor)
    except (OverflowError, ValueError):
        raise HTTPException(status_code=422, detail="Дата поза межами підтримуваного періоду") from None
    if export_format == "csv":
        return Response(
            report_csv(data), media_type="text/csv", headers={
                "Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="gramgpt-{period}-report.csv"',
            },
        )
    return data


@app.get("/api/accounts")
async def get_accounts(db: AsyncSession = Depends(get_db)):
    telemetry, _ = await account_rows(db, datetime.now(timezone.utc).replace(tzinfo=None))
    fields = ("id", "name", "phone", "username", "status", "role", "enabled", "created_at",
              "technical", "workload", "retry_at", "ready", "country")
    return [
        {
            **{key: row[key] for key in fields},
            "mailing_country": row["country"],
            "availability": {"state": row["availability_state"], "checked_at": row["checked_at"],
                             "last_success_at": row["last_success_at"]},
        }
        for row in reversed(telemetry)
    ]


class AccountAvailability(BaseModel):
    state: str = "unknown"
    checked_at: datetime | None = None
    last_success_at: datetime | None = None


def account_availability(record: TelegramAccountAvailability | None) -> AccountAvailability:
    if record is None:
        return AccountAvailability()
    return AccountAvailability(
        state=record.state,
        checked_at=record.checked_at.replace(tzinfo=timezone.utc),
        last_success_at=record.last_success_at.replace(tzinfo=timezone.utc) if record.last_success_at else None,
    )


async def record_successful_login(account: TelegramAccount, db: AsyncSession, result: dict | None = None) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    account.status = "connected"
    # Раніше username з get_me() під час входу відкидався, і поле лишалося порожнім до ручної перевірки.
    if result and "username" in result:
        account.username = result["username"]
    await db.merge(TelegramAccountAvailability(
        account_id=account.id, state="available", checked_at=now, last_success_at=now,
    ))
    await db.commit()


@app.post("/api/accounts/{account_id}/check")
async def check_account_availability(account_id: int, db: AsyncSession = Depends(get_db)) -> AccountAvailability:
    account = await get_account(account_id, db)
    require_enabled_account(account)
    if await db.scalar(select(account_restricted(account_id, datetime.now(timezone.utc).replace(tzinfo=None)))):
        raise HTTPException(409, "Для акаунта діє обмеження Telegram або очікується перевірка координатором")
    if await db.scalar(select(CoordinatorControl.id).where(coordinator_pause_condition())):
        raise HTTPException(409, "Перевірка недоступна під час загальної паузи координатора")
    phone = account.phone
    created_at = await db.scalar(select(cast(TelegramAccount.created_at, String)).where(TelegramAccount.id == account_id))
    await db.rollback()
    checked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    result = {}
    try:
        async with asyncio.timeout(15):
            result = await check_telegram_account(phone)
        state = "available" if result["connected"] else "unauthorized"
    except UserDeactivatedBanError:
        state = "banned"
    except AuthKeyUnregisteredError:
        state = "session_invalid"
    except UnauthorizedError:
        state = "unauthorized"
    except (OSError, TimeoutError):
        state = "network_error"
    except DialogSyncError as error:
        if error.category == "rate_limit":
            raise HTTPException(409, f"Telegram обмежив запити. Зачекайте {error.retry_after} с.") from None
        state = error.category if error.category in ("unauthorized", "unavailable") else "unavailable"
    except Exception:
        state = "unavailable"

    success_at = datetime.now(timezone.utc).replace(tzinfo=None) if state == "available" else None
    eligible = select(TelegramAccount.id, literal(state), literal(checked_at), literal(success_at)).where(
        TelegramAccount.id == account_id, TelegramAccount.phone == phone,
        cast(TelegramAccount.created_at, String) == created_at, TelegramAccount.enabled.is_(True),
    )
    statement = insert(TelegramAccountAvailability).from_select(
        ["account_id", "state", "checked_at", "last_success_at"], eligible,
    )
    await db.execute(statement.on_conflict_do_update(
        index_elements=[TelegramAccountAvailability.account_id],
        set_={
            "state": state, "checked_at": checked_at,
            "last_success_at": func.coalesce(statement.excluded.last_success_at, TelegramAccountAvailability.last_success_at),
        },
        where=TelegramAccountAvailability.checked_at < checked_at,
    ))
    if result.get("connected") and "username" in result:
        await db.execute(update(TelegramAccount).where(
            TelegramAccount.id == account_id, TelegramAccount.phone == phone,
            cast(TelegramAccount.created_at, String) == created_at,
        ).values(username=result["username"]))
    await db.commit()
    record = await db.get(TelegramAccountAvailability, account_id)
    if record is None:
        raise HTTPException(status_code=409, detail="Account changed during availability check")
    if record.state != "available" and channel_monitor.account_id == account_id:
        await account_coordinator.stop_background_worker("monitoring")
    return account_availability(record)


@app.post("/api/accounts")
async def create_account(
    data: TelegramAccountCreate,
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(TelegramAccount).where(TelegramAccount.phone == data.phone)
    )

    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail="This phone number is already registered"
        )

    account = TelegramAccount(
        name=data.name,
        phone=data.phone,
        status="not_connected"
    )

    db.add(account)
    await db.commit()
    await db.refresh(account)

    return {
        "id": account.id,
        "name": account.name,
        "phone": account.phone,
        "status": account.status,
        "role": account.role,
        "enabled": account.enabled,
        "created_at": account.created_at.isoformat()
    }


ACCOUNT_ROLE_FIELDS = (TelegramAccount.id, TelegramAccount.role, TelegramAccount.enabled)


@app.get("/api/accounts/roles")
async def get_account_roles(db: AsyncSession = Depends(get_db)) -> list[AccountRoleState]:
    rows = await db.execute(select(*ACCOUNT_ROLE_FIELDS).order_by(TelegramAccount.id))
    return [AccountRoleState.model_validate(row) for row in rows.mappings()]


async def save_account_roles(
    db: AsyncSession, account_ids: list[int], data: AccountRoleUpdate,
) -> list[AccountRoleState]:
    accounts = TelegramAccount.id.in_(account_ids)
    statement = update(TelegramAccount).where(accounts)
    if "expected_role" in data.model_fields_set:
        statement = statement.where(TelegramAccount.role == data.expected_role)
    rows = await db.execute(statement.values(role=data.role).returning(*ACCOUNT_ROLE_FIELDS))
    updated = {row["id"]: AccountRoleState.model_validate(row) for row in rows.mappings()}
    if len(updated) != len(account_ids):
        existing = await db.scalars(select(TelegramAccount.id).where(accounts))
        missing = sorted(set(account_ids) - set(existing))
        await db.rollback()
        if missing:
            raise HTTPException(status_code=404, detail={"missing_account_ids": missing})
        raise HTTPException(status_code=409, detail="Account role changed since it was read")
    await db.commit()
    return [updated[account_id] for account_id in account_ids]


@app.patch("/api/accounts/roles")
async def update_account_roles(
    data: BulkAccountRoleUpdate, db: AsyncSession = Depends(get_db),
) -> list[AccountRoleState]:
    return await save_account_roles(db, data.account_ids, data)


@app.get("/api/accounts/{account_id}/role")
async def get_account_role(account_id: int, db: AsyncSession = Depends(get_db)) -> AccountRoleState:
    account = await get_account(account_id, db)
    return AccountRoleState(id=account.id, role=account.role, enabled=account.enabled)


@app.patch("/api/accounts/{account_id}/role")
async def update_account_role(
    account_id: int, data: AccountRoleUpdate, db: AsyncSession = Depends(get_db),
) -> AccountRoleState:
    return (await save_account_roles(db, [account_id], data))[0]


@app.patch("/api/accounts/{account_id}/enabled")
async def update_account_enabled(
    account_id: int, data: AccountEnabledUpdate, db: AsyncSession = Depends(get_db),
) -> AccountRoleState:
    rows = await db.execute(update(TelegramAccount).where(
        TelegramAccount.id == account_id,
    ).values(enabled=data.enabled).returning(*ACCOUNT_ROLE_FIELDS))
    updated = rows.mappings().one_or_none()
    if updated is None:
        raise HTTPException(status_code=404, detail="Account not found")
    await db.commit()
    return AccountRoleState.model_validate(updated)


@app.get("/api/chats")
async def list_telegram_chats(db: AsyncSession = Depends(get_db)) -> list[CatalogChat]:
    return await get_chat_catalog(db)


@app.put("/api/chats/{chat_id}/permissions/{operation}")
async def update_chat_permission(
    chat_id: int, operation: SourceOperation, data: SourcePermissionUpdate, db: AsyncSession = Depends(get_db),
) -> SourcePermissionUpdate:
    if not -(2**63) <= chat_id < 2**63 or not await set_source_permission(db, chat_id, operation, data.allowed):
        raise HTTPException(status_code=404, detail="Chat not found")
    return data


@app.get("/api/chat-sources")
async def list_chat_sources(
    db: AsyncSession = Depends(get_db), limit: int | None = Query(None, ge=1, le=200),
    offset: int = Query(0, ge=0, le=2**31 - 1),
) -> list[str]:
    return await get_source_references(db, limit, offset)


@app.post("/api/chat-sources/import")
async def import_chat_sources(data: SourceImportRequest, db: AsyncSession = Depends(get_db)) -> SourceImportResult:
    return await import_source_references(db, data.entries)


@app.get("/api/accounts/{account_id}/chats")
async def get_account_chats(account_id: int, db: AsyncSession = Depends(get_db)) -> AccountChatSnapshot:
    await get_account(account_id, db)
    return await get_chat_snapshot(db, account_id)


@app.get("/api/accounts/{account_id}/work-hours")
async def read_account_work_hours(account_id: int, db: AsyncSession = Depends(get_db)) -> WorkHours | None:
    await get_account(account_id, db)
    hours = await db.get(TelegramAccountWorkHours, account_id)
    return WorkHours.model_validate(hours, from_attributes=True) if hours is not None else None


class AccountSyncScheduleRequest(BaseModel):
    enabled: StrictBool = False
    interval_minutes: int = Field(ge=1, le=10080, strict=True)


@app.get("/api/accounts/{account_id}/sync-schedule")
async def read_account_sync_schedule(
    account_id: int, db: AsyncSession = Depends(get_db),
) -> CoordinatorScheduleEntry | None:
    await get_account(account_id, db)
    schedule = await db.scalar(select(CoordinatorSchedule).where(
        CoordinatorSchedule.account_id == account_id, CoordinatorSchedule.task_type == "sync",
    ))
    return CoordinatorScheduleEntry.from_record(schedule) if schedule is not None else None


@app.put("/api/accounts/{account_id}/sync-schedule")
async def save_account_sync_schedule(
    account_id: int, data: AccountSyncScheduleRequest, db: AsyncSession = Depends(get_db),
) -> CoordinatorScheduleEntry:
    account = await get_account(account_id, db)
    if data.enabled and (not account.enabled or account.status != "connected"):
        raise HTTPException(status_code=409, detail="Для синхронізації потрібен підключений активний акаунт")
    interval = data.interval_minutes * 60
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    statement = insert(CoordinatorSchedule).values(
        task_type="sync", account_id=account_id, enabled=data.enabled, interval_seconds=interval,
        next_run_at=now + timedelta(seconds=interval),
    )
    schedule = await db.scalar(statement.on_conflict_do_update(
        index_elements=[CoordinatorSchedule.task_type, CoordinatorSchedule.account_id],
        set_={
            "enabled": statement.excluded.enabled,
            "interval_seconds": statement.excluded.interval_seconds,
            "next_run_at": case(
                (CoordinatorSchedule.interval_seconds == interval, CoordinatorSchedule.next_run_at),
                else_=statement.excluded.next_run_at,
            ),
        },
    ).returning(CoordinatorSchedule))
    await db.commit()
    return CoordinatorScheduleEntry.from_record(schedule)


@app.put("/api/accounts/{account_id}/work-hours")
async def save_account_work_hours(account_id: int, data: WorkHours, db: AsyncSession = Depends(get_db)) -> WorkHours:
    await get_account(account_id, db)
    await save_work_hours(db, TelegramAccountWorkHours, account_id, data)
    return data


@app.delete("/api/accounts/{account_id}/work-hours", status_code=204)
async def clear_account_work_hours(account_id: int, db: AsyncSession = Depends(get_db)) -> Response:
    await get_account(account_id, db)
    await db.execute(delete(TelegramAccountWorkHours).where(TelegramAccountWorkHours.account_id == account_id))
    await db.commit()
    return Response(status_code=204)


@app.post("/api/accounts/{account_id}/chats/sync")
async def sync_telegram_account_chats(account_id: int, db: AsyncSession = Depends(get_db)) -> AccountChatSnapshot:
    account = await get_account(account_id, db)
    require_enabled_account(account)
    if account.status != "connected":
        raise HTTPException(status_code=409, detail="Потрібен підключений акаунт")
    if await db.scalar(select(account_restricted(account_id, datetime.now(timezone.utc).replace(tzinfo=None)))):
        raise HTTPException(409, "Синхронізація очікує завершення обмеження Telegram")

    try:
        return await sync_account_chats(db, account)
    except ChatSyncConflict:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Account or chat snapshot changed during synchronization") from None
    except DialogSyncError as error:
        if error.category == "rate_limit":
            raise HTTPException(
                status_code=429, detail="Telegram rate limit",
                headers={"Retry-After": str(error.retry_after)},
            ) from None
        if error.category == "unauthorized":
            raise HTTPException(status_code=409, detail="Telegram session is not authorized") from None
        if error.category == "timeout":
            raise HTTPException(status_code=504, detail="Telegram synchronization timed out") from None
        raise HTTPException(status_code=502, detail="Telegram synchronization failed") from None


@app.delete("/api/accounts/{account_id}")
async def delete_account(
    account_id: int,
    db: AsyncSession = Depends(get_db)
):
    account = await get_account(account_id, db)

    await db.delete(account)
    await db.commit()

    return {"message": "Account deleted successfully"}



@app.post("/api/accounts/{account_id}/connect")
async def connect_telegram_account(
    account_id: int,
    db: AsyncSession = Depends(get_db)
):
    account = await get_account(account_id, db)
    require_enabled_account(account)

    try:
        result = await send_login_code(account.phone)

        if result["status"] == "already_authorized":
            await record_successful_login(account, db)

        return result

    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))


@app.post("/api/accounts/{account_id}/verify")
async def verify_telegram_code(
    account_id: int,
    data: LoginCodeRequest,
    db: AsyncSession = Depends(get_db)
):
    account = await get_account(account_id, db)
    require_enabled_account(account)

    try:
        result = await complete_login(account.phone, data.code)

        if result["status"] == "authorized":
            await record_successful_login(account, db, result)

        return result

    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))


@app.post("/api/accounts/{account_id}/password")
async def verify_telegram_password(
    account_id: int,
    data: LoginPasswordRequest,
    db: AsyncSession = Depends(get_db)
):
    account = await get_account(account_id, db)
    require_enabled_account(account)

    try:
        result = await complete_password_login(
            account.phone,
            data.password
        )

        if result["status"] == "authorized":
            await record_successful_login(account, db, result)

        return result

    except Exception as error:
        raise HTTPException(status_code=400, detail=str(error))

@app.post("/api/accounts/{account_id}/comments")
async def get_comments(
    account_id: int,
    request: CommentsRequest,
    db: AsyncSession = Depends(get_db)
):
    account = await get_account(account_id, db)
    require_enabled_account(account)
    await require_unrestricted_account(account_id, db)

    try:
        comments = await get_post_comments(
            phone=account.phone,
            channel=request.channel,
            post_id=request.post_id
        )

        return {
            "status": "success",
            "count": len(comments),
            "comments": comments
        }

    except ValueError as error:
        raise HTTPException(
            status_code=400,
            detail=str(error)
        )

@app.get("/api/neuro-presets")
async def get_neuro_presets(
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(NeuroPreset).order_by(NeuroPreset.id.desc())
    )

    presets = result.scalars().all()

    return [
        {
            "id": preset.id,
            "name": preset.name,
            "settings": preset.settings,
            "created_at": preset.created_at.isoformat()
        }
        for preset in presets
    ]


@app.post("/api/neuro-presets")
async def create_neuro_preset(
    data: NeuroPresetCreate,
    db: AsyncSession = Depends(get_db)
):
    preset = NeuroPreset(
        name=data.name,
        settings=data.settings
    )

    db.add(preset)
    await db.commit()
    await db.refresh(preset)

    return {
        "id": preset.id,
        "name": preset.name,
        "settings": preset.settings,
        "created_at": preset.created_at.isoformat()
    }

@app.delete("/api/neuro-presets/{preset_id}")
async def delete_neuro_preset(
    preset_id: int,
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(NeuroPreset).where(NeuroPreset.id == preset_id)
    )

    preset = result.scalar_one_or_none()

    if not preset:
        raise HTTPException(
            status_code=404,
            detail="Preset not found"
        )

    await db.delete(preset)
    await db.commit()

    return {"message": "Preset deleted successfully"}


@app.put("/api/neuro-presets/{preset_id}")
async def update_neuro_preset(
    preset_id: int,
    data: NeuroPresetUpdate,
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(NeuroPreset).where(NeuroPreset.id == preset_id)
    )

    preset = result.scalar_one_or_none()

    if not preset:
        raise HTTPException(
            status_code=404,
            detail="Preset not found"
        )

    preset.name = data.name
    preset.settings = data.settings

    await db.commit()
    await db.refresh(preset)

    return {
        "id": preset.id,
        "name": preset.name,
        "settings": preset.settings,
        "created_at": preset.created_at.isoformat()
    }

    
class TelegramChannelCreate(BaseModel):
    username: str = Field(min_length=5, max_length=32)


@app.get("/api/channels")
async def get_channels(
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(TelegramChannel).order_by(TelegramChannel.id.desc())
    )

    channels = result.scalars().all()

    return [
        {
            "id": channel.id,
            "username": channel.username,
            "telegram_chat_id": channel.telegram_chat_id,
            "created_at": channel.created_at.isoformat()
        }
        for channel in channels
    ]


@app.post("/api/channels")
async def create_channel(
    data: TelegramChannelCreate,
    db: AsyncSession = Depends(get_db)
):
    import re

    username = data.username.strip().lstrip("@")

    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username):
        raise HTTPException(
            status_code=400,
            detail="Invalid Telegram channel username"
        )

    username = username.lower()

    result = await db.execute(
        select(TelegramChannel).where(
            TelegramChannel.username == username
        )
    )

    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail="Channel already exists"
        )

    channel = TelegramChannel(username=username)

    db.add(channel)
    await db.commit()
    await db.refresh(channel)

    return {
        "id": channel.id,
        "username": channel.username,
        "created_at": channel.created_at.isoformat()
    }

@app.delete("/api/channels/{channel_id}")
async def delete_channel(
    channel_id: int,
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(TelegramChannel).where(
            TelegramChannel.id == channel_id
        )
    )

    channel = result.scalar_one_or_none()

    if not channel:
        raise HTTPException(
            status_code=404,
            detail="Channel not found"
        )

    await db.delete(channel)
    await db.commit()

    return {"message": "Channel deleted successfully"}



@app.get("/api/channels/{channel_id}/posts")
async def get_channel_posts_api(
    channel_id: int,
    account_id: int,
    limit: int = 10,
    db: AsyncSession = Depends(get_db)
):
    if not 1 <= limit <= 100:
        raise HTTPException(
            status_code=400,
            detail="Limit must be between 1 and 100"
        )

    channel_result = await db.execute(
        select(TelegramChannel).where(
            TelegramChannel.id == channel_id
        )
    )

    channel = channel_result.scalar_one_or_none()

    if not channel:
        raise HTTPException(
            status_code=404,
            detail="Channel not found"
        )

    account_result = await db.execute(
        select(TelegramAccount).where(
            TelegramAccount.id == account_id
        )
    )

    account = account_result.scalar_one_or_none()

    if not account or account.status != "connected":
        raise HTTPException(
            status_code=400,
            detail="Telegram account is not connected"
        )
    require_enabled_account(account)
    await require_unrestricted_account(account_id, db)

    try:
        posts = await get_channel_posts(
            phone=account.phone,
            channel=channel.username,
            limit=limit
        )

        return {
            "channel": channel.username,
            "count": len(posts),
            "posts": posts
        }

    except Exception as error:
        raise HTTPException(
            status_code=400,
            detail=str(error)
        )
MONITOR_SETTINGS_FILE = Path(__file__).resolve().parent / "data" / "monitor_settings.json"

def load_monitor_settings():
    if not MONITOR_SETTINGS_FILE.exists():
        return

    try:
        settings = json.loads(
            MONITOR_SETTINGS_FILE.read_text(encoding="utf-8")
        )

        mode = settings.get("comment_mode")
        if mode in ("random", "keywords", "all"):
            channel_monitor.comment_mode = mode

        keywords = settings.get("keywords")
        if isinstance(keywords, list):
            channel_monitor.keywords = keywords

    except (OSError, ValueError, TypeError) as error:
        print(f"Помилка завантаження налаштувань: {error}")
class MonitorSettingsRequest(BaseModel):
    comment_mode: str = "keywords"
    keywords: list[str] = []


@app.post("/api/monitor/settings")
async def update_monitor_settings(data: MonitorSettingsRequest):
    if data.comment_mode not in ["random", "keywords", "all"]:
        raise HTTPException(
            status_code=400,
            detail="Невідомий режим коментування"
        )

    channel_monitor.comment_mode = data.comment_mode
    channel_monitor.keywords = [
        word.strip()
        for word in data.keywords
        if word.strip()
    ]
    MONITOR_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)

    MONITOR_SETTINGS_FILE.write_text(
        json.dumps({
            "comment_mode": channel_monitor.comment_mode,
            "keywords": channel_monitor.keywords
        }, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )
    return {
        "message": "Налаштування моніторингу збережено",
        "comment_mode": channel_monitor.comment_mode,
        "keywords": channel_monitor.keywords
    }

        
class MonitorStartRequest(BaseModel):
    account_id: int
    channel_ids: list[int] = Field(default_factory=list)


@app.post("/api/monitor/start")
async def start_monitor(
    data: MonitorStartRequest,
    db: AsyncSession = Depends(get_db)
):
    account = await get_account(data.account_id, db)
    require_enabled_account(account)
    availability = await db.get(TelegramAccountAvailability, account.id)
    if availability is not None and availability.state != "available":
        raise HTTPException(status_code=409, detail="Перевірте доступність Telegram-акаунта")

    if account.status != "connected":
        raise HTTPException(
            status_code=400,
            detail="Вибраний Telegram-акаунт не підключений"
        )

    if channel_monitor.task and not channel_monitor.task.done():
        raise HTTPException(
            status_code=409,
            detail="Спочатку зупини поточний моніторинг"
        )

    if not data.channel_ids:
        raise HTTPException(
            status_code=400,
            detail="Вибери хоча б один канал для моніторингу"
        )

    if not await db.scalar(select(automation_allowed())):
        raise HTTPException(status_code=409, detail="Автоматизацію вимкнено або призупинено")

    allowed = await db.scalars(allowed_monitor_channels(account.id, data.channel_ids))
    if set(allowed) != set(data.channel_ids):
        raise HTTPException(status_code=409, detail="Потрібні доступ акаунта і дозвіл моніторингу для кожного джерела")
    channel_monitor.account_id = account.id
    channel_monitor.channel_ids = list(dict.fromkeys(data.channel_ids))
    started = await account_coordinator.start_background_worker("monitoring")

    return {
        "running": True,
        "message": (
            "Моніторинг запущено"
            if started
            else "Моніторинг уже працює"
        )
    }


@app.post("/api/monitor/stop")
async def stop_monitor():
    await account_coordinator.stop_background_worker("monitoring")

    return {
        "running": False,
        "message": "Моніторинг зупинено"
    }


@app.get("/api/monitor/posts")
async def get_monitored_posts(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(MonitoredPost, TelegramChannel.username, MessageClassification, CommentDraft)
        .join(
            TelegramChannel,
            MonitoredPost.channel_id == TelegramChannel.id
        )
        .outerjoin(MessageClassification, and_(
            MessageClassification.chat_id == MonitoredPost.telegram_chat_id,
            MessageClassification.message_id == MonitoredPost.post_id,
        ))
        .outerjoin(CommentDraft, and_(
            CommentDraft.channel_id == MonitoredPost.channel_id, CommentDraft.post_id == MonitoredPost.post_id,
        ))
        .order_by(MonitoredPost.id.desc())
        .limit(50)
    )

    return [
        {
            "id": post.id,
            "channel": username,
            "post_id": post.post_id,
            "text": post.text,
            "classification": JobRequestClassification.model_validate(classification, from_attributes=True)
            if classification is not None and classification.text_hash == message_text_hash(post.text)
            else None,
            "comment_draft": {"text": draft.text, "status": draft.status} if draft is not None else None,
        }
        for post, username, classification, draft in result.all()
    ]

@app.get("/api/monitor/status")
async def monitor_status():
    running = (
        channel_monitor.task is not None
        and not channel_monitor.task.done()
    )

    return {
        "running": running,
        "account_id": channel_monitor.account_id,
        "channel_ids": channel_monitor.channel_ids,
        "interval_seconds": channel_monitor.interval,
        "last_error": channel_monitor.last_error,
        "comment_mode": channel_monitor.comment_mode
    }

class CommentDraftRequest(BaseModel):
    channel: str
    post_id: int
    text: str

@app.post("/api/comment-drafts")
async def save_comment_draft(
    data: CommentDraftRequest,
    db: AsyncSession = Depends(get_db)
):
    username = data.channel.strip().lstrip("@").lower()

    result = await db.execute(
        select(TelegramChannel).where(
            TelegramChannel.username == username
        )
    )

    channel = result.scalar_one_or_none()

    if not channel:
        raise HTTPException(
            status_code=404,
            detail="Канал не знайдено"
        )

    statement = insert(CommentDraft).values(channel_id=channel.id, post_id=data.post_id, text=data.text, status="draft")
    draft = await db.scalar(statement.on_conflict_do_update(
        index_elements=[CommentDraft.channel_id, CommentDraft.post_id],
        set_={"text": data.text, "status": case((CommentDraft.text != data.text, "draft"), else_=CommentDraft.status)},
        where=CommentDraft.status != "published",
    ).returning(CommentDraft))
    if draft is None:
        raise HTTPException(status_code=409, detail="Опублікований коментар не можна редагувати")
    await db.commit()

    return {
        "success": True,
        "id": draft.id,
        "channel": username,
        "post_id": draft.post_id,
        "text": draft.text,
        "status": draft.status
    }

@app.get("/api/comment-drafts")
async def get_comment_drafts(
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(CommentDraft, TelegramChannel.username)
        .join(
            TelegramChannel,
            CommentDraft.channel_id == TelegramChannel.id
        )
        .order_by(CommentDraft.id.desc())
    )

    return [
        {
            "id": draft.id,
            "channel": username,
            "post_id": draft.post_id,
            "text": draft.text,
            "status": draft.status
        }
        for draft, username in result.all()
    ]
class CommentDraftStatusRequest(BaseModel):
    status: str


@app.patch("/api/comment-drafts/{draft_id}/status")
async def update_comment_draft_status(
    draft_id: int,
    data: CommentDraftStatusRequest,
    db: AsyncSession = Depends(get_db)
):
    if data.status not in ["draft", "approved", "rejected"]:
        raise HTTPException(
            status_code=400,
            detail="Невідомий статус чернетки"
        )

    result = await db.execute(
        select(CommentDraft).where(
            CommentDraft.id == draft_id
        )
    )

    draft = result.scalar_one_or_none()

    if not draft:
        raise HTTPException(
            status_code=404,
            detail="Чернетку не знайдено"
        )

    if draft.status == "published":
        raise HTTPException(
            status_code=409,
            detail="Коментар уже опубліковано"
        )

    if data.status == "approved" and not draft.text.strip():
        raise HTTPException(
            status_code=400,
            detail="Коментар не може бути порожнім"
        )

    draft.status = data.status

    await db.commit()
    await db.refresh(draft)

    return {
        "success": True,
        "id": draft.id,
        "status": draft.status
    }
class ClassifyJobRequest(BaseModel):
    post_text: str
    chat_id: int | None = Field(default=None, ge=-(2**63), le=2**63 - 1)
    message_id: int | None = Field(default=None, gt=0, le=2**63 - 1)

    @model_validator(mode="after")
    def validate_message_identity(self):
        if (self.chat_id is None) != (self.message_id is None):
            raise ValueError("Вкажіть chat_id і message_id разом")
        return self


@app.post("/api/ai/classify-job-request", response_model=JobRequestClassification)
async def classify_job_request_api(data: ClassifyJobRequest, db: AsyncSession = Depends(get_db)):
    if not data.post_text.strip():
        raise HTTPException(
            status_code=400,
            detail="Текст повідомлення не може бути порожнім",
        )

    try:
        if data.chat_id is not None and data.message_id is not None:
            return await classify_and_store(db, data.chat_id, data.message_id, data.post_text)
        return await asyncio.to_thread(classify_job_request, data.post_text)
    except GeminiError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from None


class GenerateCommentRequest(BaseModel):
    post_text: str
    prompt_type: str = "positive"
    language: str = "auto"
    custom_prompt: str = ""
    comment_length: str = "short"



@app.post("/api/ai/generate-comment")
async def generate_ai_comment(data: GenerateCommentRequest):
    if not data.post_text.strip():
        raise HTTPException(
            status_code=400,
            detail="Текст допису не може бути порожнім"
        )

    try:
        comment = await asyncio.to_thread(
            generate_comment,
            post_text=data.post_text,
            prompt_type=data.prompt_type,
            language=data.language,
            custom_prompt=data.custom_prompt,
            comment_length=data.comment_length
        )

        return {
            "success": True,
            "comment": comment
        }

    except GeminiError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from None

class TelegramAccountCheckRequest(BaseModel):
    phone: str


@app.post("/api/telegram/check-account")
async def check_account_connection(data: TelegramAccountCheckRequest, db: AsyncSession = Depends(get_db)):
    if not data.phone.strip():
        raise HTTPException(
            status_code=400,
            detail="Номер телефону не вказано"
        )

    phone_number = normalize_phone(data.phone)
    disabled_phones = await db.scalars(select(TelegramAccount.phone).where(TelegramAccount.enabled.is_(False)))
    if any(normalize_phone(phone) == phone_number for phone in disabled_phones):
        raise HTTPException(status_code=409, detail="Telegram account is disabled")

    try:
        result = await check_telegram_account(data.phone)
        return result

    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Не вдалося перевірити Telegram-акаунт"
        ) from None
class CoordinatorSettingsRequest(BaseModel):
    enabled: bool = False
    maxPostsPerGroupPerDay: int = Field(default=2, ge=1, le=2)
    preventDuplicates: bool = True
    requireApproval: bool = True
    task_priorities: dict[TaskType, Annotated[int, Field(ge=-100, le=100, strict=True)]] = Field(default_factory=dict)
    task_concurrency: int = Field(default=2, ge=1, le=8, strict=True)
    task_queue_limit: int = Field(default=100, ge=1, le=1000, strict=True)
    task_max_retries: int = Field(default=2, ge=0, le=5, strict=True)


@app.get("/api/coordinator/settings")
async def get_coordinator_settings(db: AsyncSession = Depends(get_db)):
    settings = await asyncio.to_thread(account_coordinator.get_settings)
    return {**settings, "enabled": (await get_automation(db)).enabled}


@app.get("/api/coordinator/role-work-hours/{role}")
async def read_role_work_hours(role: AccountRole, db: AsyncSession = Depends(get_db)) -> WorkHours | None:
    hours = await db.get(CoordinatorRoleWorkHours, role)
    return WorkHours.model_validate(hours, from_attributes=True) if hours is not None else None


@app.put("/api/coordinator/role-work-hours/{role}")
async def save_role_work_hours(role: AccountRole, data: WorkHours, db: AsyncSession = Depends(get_db)) -> WorkHours:
    await save_work_hours(db, CoordinatorRoleWorkHours, role, data)
    return data


@app.delete("/api/coordinator/role-work-hours/{role}", status_code=204)
async def clear_role_work_hours(role: AccountRole, db: AsyncSession = Depends(get_db)) -> Response:
    await db.execute(delete(CoordinatorRoleWorkHours).where(CoordinatorRoleWorkHours.role == role))
    await db.commit()
    return Response(status_code=204)


@app.put("/api/coordinator/settings")
async def update_coordinator_settings(
    data: CoordinatorSettingsRequest, db: AsyncSession = Depends(get_db),
):
    settings = data.model_dump(exclude_unset=True)
    if "enabled" in settings:
        await change_automation(db, settings.pop("enabled"))
    saved = await asyncio.to_thread(account_coordinator.update_settings, settings)
    return {**saved, "enabled": (await get_automation(db)).enabled}


@app.get("/api/coordinator/status")
async def get_coordinator_status(db: AsyncSession = Depends(get_db)):
    status = await asyncio.to_thread(account_coordinator.get_status)
    automation = await get_automation(db)
    pause = await db.scalar(select(CoordinatorControl).where(coordinator_pause_condition()))
    until = pause.paused_until if pause is not None else None
    return {
        **status,
        "enabled": automation.enabled,
        "automation": automation,
        "running": account_coordinator.dispatch_running,
        "paused": pause is not None,
        "pause_reason": pause.pause_reason if pause is not None else None,
        "paused_until": until.replace(tzinfo=timezone.utc) if until else None,
        "tasks": await account_coordinator.task_stats(db),
    }


@app.post("/api/coordinator/start")
async def start_coordinator(db: AsyncSession = Depends(get_db)):
    if not await db.scalar(select(automation_allowed(allow_paused=True))):
        raise HTTPException(status_code=409, detail="Автоматизацію вимкнено")
    try:
        await account_coordinator.start_background_worker("coordinator")
    except CoordinatorAlreadyRunning:
        raise HTTPException(status_code=409, detail="Координатор уже працює в іншому процесі") from None
    await save_dispatch_preference(db, True)
    return await get_coordinator_status(db)


async def save_dispatch_preference(db, enabled):
    statement = insert(CoordinatorDispatchPreference).values(id=1, enabled=enabled)
    await db.execute(statement.on_conflict_do_update(
        index_elements=[CoordinatorDispatchPreference.id], set_={"enabled": enabled},
    ))
    await db.commit()


@app.post("/api/coordinator/stop")
async def stop_coordinator(db: AsyncSession = Depends(get_db)):
    await save_dispatch_preference(db, False)
    await account_coordinator.stop_background_worker("coordinator")
    return await get_coordinator_status(db)


@app.post("/api/coordinator/pause")
async def pause_coordinator(request: Request, db: AsyncSession = Depends(get_db)):
    await account_coordinator.pause_dispatch(db)
    await asyncio.gather(
        account_coordinator.stop_background_worker("monitoring"),
        account_coordinator.stop_background_worker("classification"),
    )
    request.app.state.classification_queue.queue.catalog_dispatch_enabled = False
    return await get_coordinator_status(db)


async def stop_automation_workers() -> None:
    await asyncio.gather(*(
        account_coordinator.stop_background_worker(name) for name in ("coordinator", "monitoring", "classification")
    ))


async def change_automation(db: AsyncSession, enabled: bool) -> None:
    if not await set_automation(db, enabled):
        raise HTTPException(status_code=409, detail="Спочатку скиньте аварійну зупинку")
    if not enabled:
        await save_dispatch_preference(db, False)
        await stop_automation_workers()


@app.put("/api/coordinator/automation")
async def update_automation(data: AutomationSwitch, db: AsyncSession = Depends(get_db)):
    await change_automation(db, data.enabled)
    return await get_coordinator_status(db)


@app.post("/api/coordinator/emergency-stop")
async def emergency_stop_automation(db: AsyncSession = Depends(get_db)):
    await emergency_stop(db)
    await save_dispatch_preference(db, False)
    await stop_automation_workers()
    return await get_coordinator_status(db)


@app.post("/api/coordinator/reset-emergency")
async def reset_emergency_automation(db: AsyncSession = Depends(get_db)):
    await reset_emergency(db)
    return await get_coordinator_status(db)


@app.post("/api/coordinator/resume")
async def resume_coordinator(request: Request, db: AsyncSession = Depends(get_db)):
    if not await account_coordinator.resume_dispatch(db):
        raise HTTPException(status_code=409, detail="Ще триває обмеження Telegram")
    if account_coordinator.dispatch_running:
        await request.app.state.classification_queue.enable_coordinator_analysis()
    return await get_coordinator_status(db)


@app.get("/api/coordinator/stats")
async def get_coordinator_stats(db: AsyncSession = Depends(get_db)):
    return await account_coordinator.task_stats(db)


@app.get("/api/coordinator/tasks")
async def get_coordinator_tasks(
    status: TaskStatus | None = None, limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0), db: AsyncSession = Depends(get_db),
) -> list[CoordinatorTaskEntry]:
    return await account_coordinator.task_list(db, status, limit, offset)


@app.get("/api/coordinator/task-activity")
async def get_coordinator_task_activity(
    limit: int = Query(default=50, ge=1, le=200), db: AsyncSession = Depends(get_db),
) -> list[TaskActivityEntry]:
    return await account_coordinator.task_activity(db, limit)


@app.get("/api/coordinator/schedules")
async def list_coordinator_schedules(
    limit: int = Query(default=100, ge=1, le=200), offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> list[CoordinatorScheduleEntry]:
    schedules = await db.scalars(select(CoordinatorSchedule).order_by(
        CoordinatorSchedule.next_run_at.asc().nulls_last(), CoordinatorSchedule.id,
    ).limit(limit).offset(offset))
    return [CoordinatorScheduleEntry.from_record(schedule) for schedule in schedules]


@app.post("/api/coordinator/schedules", status_code=201)
async def create_coordinator_schedule(
    data: CoordinatorScheduleRequest, db: AsyncSession = Depends(get_db),
) -> CoordinatorScheduleEntry:
    if data.task_type == "sync" and data.chat_id is not None:
        raise HTTPException(status_code=422, detail="Розклад синхронізації не потребує чату")
    if data.task_type != "sync" and (data.chat_id is None or await db.get(TelegramChat, data.chat_id) is None):
        raise HTTPException(status_code=404, detail="Джерело розкладу не знайдено")
    if data.account_id is not None:
        await get_account(data.account_id, db)
    schedule = CoordinatorSchedule(
        task_type=data.task_type, chat_id=data.chat_id, account_id=data.account_id,
        enabled=data.enabled, interval_seconds=data.interval_seconds,
        next_run_at=data.run_at.astimezone(timezone.utc).replace(tzinfo=None),
    )
    db.add(schedule)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "Для цього акаунта вже є розклад цієї операції") from None
    return CoordinatorScheduleEntry.from_record(schedule)


@app.patch("/api/coordinator/schedules/{schedule_id}")
async def update_coordinator_schedule(
    schedule_id: int, data: CoordinatorScheduleToggle, db: AsyncSession = Depends(get_db),
) -> CoordinatorScheduleEntry:
    if not 0 < schedule_id < 2**63:
        raise HTTPException(status_code=404, detail="Розклад не знайдено")
    statement = update(CoordinatorSchedule).where(CoordinatorSchedule.id == schedule_id)
    if data.enabled:
        statement = statement.where(CoordinatorSchedule.next_run_at.is_not(None))
    schedule = await db.scalar(statement.values(enabled=data.enabled).returning(CoordinatorSchedule))
    if schedule is None:
        if await db.get(CoordinatorSchedule, schedule_id) is None:
            raise HTTPException(status_code=404, detail="Розклад не знайдено")
        raise HTTPException(status_code=409, detail="Одноразовий розклад уже виконано")
    await db.commit()
    return CoordinatorScheduleEntry.from_record(schedule)



@app.get("/api/coordinator/groups")
async def get_coordinator_groups():
    import sqlite3

    with sqlite3.connect(account_coordinator.db_path) as conn:
        conn.row_factory = sqlite3.Row

        rows = conn.execute("""
            SELECT
                id,
                username,
                assigned_account_id,
                enabled,
                created_at
            FROM coordinator_groups
            ORDER BY id DESC
        """).fetchall()

    return [
        {
            **dict(row),
            "enabled": bool(row["enabled"])
        }
        for row in rows
    ]


class CoordinatorGroupCreate(BaseModel):
    username: str = Field(min_length=3, max_length=255)


@app.post("/api/coordinator/groups")
async def add_coordinator_group(data: CoordinatorGroupCreate):
    import sqlite3

    username = data.username.strip()

    username = username.replace("https://t.me/", "")
    username = username.replace("http://t.me/", "")
    username = username.replace("t.me/", "")
    username = username.lstrip("@").strip("/")

    if "/" in username or not username:
        raise HTTPException(
            status_code=400,
            detail="Вкажи коректний username Telegram-групи"
        )

    try:
        with sqlite3.connect(account_coordinator.db_path) as conn:
            cursor = conn.execute(
                """
                INSERT INTO coordinator_groups
                (username, assigned_account_id, enabled, created_at)
                VALUES (?, NULL, 1, ?)
                """,
                (
                    username,
                    datetime.now(timezone.utc).isoformat()
                )
            )

            group_id = cursor.lastrowid

    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Ця група вже додана"
        )

    account_coordinator.log_activity(
        action_type="group_added",
        status="success",
        group_id=group_id,
        details=f"Додано Telegram-групу @{username}"
    )

    return {
        "id": group_id,
        "username": username,
        "assigned_account_id": None,
        "enabled": True
    }

class CoordinatorGroupAssign(BaseModel):
    account_id: int | None = None


@app.patch("/api/coordinator/groups/{group_id}/assign")
async def assign_coordinator_group(
    group_id: int,
    data: CoordinatorGroupAssign,
    db: AsyncSession = Depends(get_db)
):
    import sqlite3

    if data.account_id is not None:
        await get_account(data.account_id, db)

    with closing(sqlite3.connect(account_coordinator.db_path)) as conn, conn:
        group = conn.execute(
            "SELECT id FROM coordinator_groups WHERE id = ?",
            (group_id,)
        ).fetchone()

        if not group:
            raise HTTPException(
                status_code=404,
                detail="Telegram-групу не знайдено"
            )

        conn.execute(
            """
            UPDATE coordinator_groups
            SET assigned_account_id = ?
            WHERE id = ?
            """,
            (data.account_id, group_id)
        )

    return {
        "id": group_id,
        "assigned_account_id": data.account_id,
        "message": "Призначення акаунта збережено"
    }


class CoordinatorGroupStatus(BaseModel):
    enabled: bool


@app.patch("/api/coordinator/groups/{group_id}/status")
async def update_coordinator_group_status(
    group_id: int,
    data: CoordinatorGroupStatus
):
    import sqlite3

    with sqlite3.connect(account_coordinator.db_path) as conn:
        group = conn.execute(
            "SELECT id FROM coordinator_groups WHERE id = ?",
            (group_id,)
        ).fetchone()

        if not group:
            raise HTTPException(
                status_code=404,
                detail="Telegram-групу не знайдено"
            )

        conn.execute(
            """
            UPDATE coordinator_groups
            SET enabled = ?
            WHERE id = ?
            """,
            (int(data.enabled), group_id)
        )

    return {
        "id": group_id,
        "enabled": data.enabled,
        "message": "Статус групи оновлено"
    }

@app.get("/api/coordinator/groups/active")
async def get_active_coordinator_groups():
    return account_coordinator.get_active_groups()



@app.get("/api/coordinator/activity")
async def get_coordinator_activity(limit: int = 50):
    import sqlite3

    limit = max(1, min(limit, 200))

    with sqlite3.connect(account_coordinator.db_path) as conn:
        conn.row_factory = sqlite3.Row

        rows = conn.execute(
            """
            SELECT
                id,
                account_id,
                group_id,
                action_type,
                status,
                created_at,
                details
            FROM coordinator_activity
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,)
        ).fetchall()

    return [dict(row) for row in rows]



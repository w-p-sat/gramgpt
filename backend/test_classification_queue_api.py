import asyncio
import sqlite3
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

try:
    from httpx2 import ASGITransport, AsyncClient
except ImportError:
    from httpx import ASGITransport, AsyncClient

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.errors import FloodWaitError
from telethon.tl.types import Channel, Chat, ChatAdminRights, ChatBannedRights, ChatPhotoEmpty, User

with (
    patch("dotenv.load_dotenv"),
    patch("google.genai.Client"),
    patch.dict("os.environ", {"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "test-only"}),
    patch("sqlite3.connect"),
):
    import main

from ai_service import GeminiError, JobRequestClassification
import ai_service
from classification_queue import ClassificationQueue
import database
from coordinator_service import CoordinatorQueueFull
from classification_service import classify_and_store
from gemini_metrics import record_gemini_usage
from database import Base
from models import (
    AutomationControl,
    Candidate,
    CandidateDialogEvent,
    CandidateInquiry,
    CandidateInquiryAnalysis,
    CandidateInquiryReceipt,
    CandidateReplyDraft,
    ClassificationJob,
    ClassificationJobError,
    CommentDraft,
    CoordinatorControl,
    CoordinatorDispatchLease,
    CoordinatorSchedule,
    CoordinatorTask,
    CoordinatorTaskActivity,
    MonitoredPost,
    PublicationPlan,
    TelegramAccount,
    TelegramAccountChat,
    TelegramAccountAvailability,
    TelegramChannel,
    TelegramChat,
    TelegramChatMonitorState,
    TelegramSourcePermission,
    Vacancy,
)
from telegram_service import (
    InboundInquiryMessage, PublicationNotSent, account_dialog, guarded_telegram_read,
    publish_recruiting_announcement,
)


PREFIX = "/api/classification-queue"
parser_source_worker = main.parser_source_worker
parser_web_worker = main.parser_web_worker


class ClassificationQueueAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        coordinator = main.account_coordinator
        self.enterContext(patch.object(coordinator, "db_path", Path(directory) / "coordinator.db"))
        coordinator.init_db()
        coordinator.init_activity_log()
        self.db_path = Path(directory) / "api.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{self.db_path.as_posix()}")
        self.engine = engine
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def init_db():
            async with engine.begin() as db:
                await db.run_sync(Base.metadata.create_all)

        @asynccontextmanager
        async def no_catalog_refresh():
            # The real refresh downloads the TGSonar export; tests stay offline.
            yield

        # Приймач «Повідомлень» відкривав би постійні з'єднання з Telegram; тести офлайн.
        self.enterContext(patch.object(main.messenger_api.receiver, "start", lambda: None))
        self.enterContext(patch.multiple(
            main, init_db=init_db, close_db=engine.dispose, auto_refresh=no_catalog_refresh,
            AsyncSessionLocal=self.sessions, load_monitor_settings=lambda: None,
            ClassificationQueue=self.make_queue,
            parser_source_worker=lambda sessions: parser_source_worker(
                sessions, Path(directory) / "source_registry.db", Path(directory) / "source_catalog.db",
                dispatch_path=Path(directory) / "web_search.db",
            ),
            parser_web_worker=lambda sessions, **settings: parser_web_worker(
                sessions, Path(directory) / "web_search.db", Path(directory) / "source_catalog.db", **settings,
            ),
        ))
        self.enterContext(patch("group_discovery_api.WEB_DB", Path(directory) / "web_search.db"))
        # Approved catalog sources would download the real TGSonar export; tests stay offline.
        self.enterContext(patch("parser_source_registry.refresh_tgsonar", side_effect=OSError("offline test")))
        self.result = JobRequestClassification(
            is_job_seeker=True, occupation=None, country=None,
            confidence=0.9, reason="Synthetic job search",
        )
        self.classify = self.enterContext(
            patch("classification_service.classify_job_request", return_value=self.result)
        )

    def make_queue(self, allowed_chat_ids, *, sessions):
        self.assertEqual(allowed_chat_ids, ())
        return ClassificationQueue((-100,), sessions=sessions, poll_interval=0.01, retry_delay=0)

    @asynccontextmanager
    async def backend(self, *, automation_on=True):
        async with main.app.router.lifespan_context(main.app):
            if automation_on:
                async with self.sessions() as db:
                    if await db.get(AutomationControl, 1) is None:
                        db.add(AutomationControl(id=1, enabled=True))
                        await db.commit()
            async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
                yield client, main.app.state.classification_queue.queue

    async def request(self, client, method, route, **options):
        response = await client.request(method, PREFIX + route, **options)
        self.assertEqual(response.status_code, 200)
        return response.json()

    async def wait_for(self, client, route, field, value):
        async with asyncio.timeout(5):
            while (await self.request(client, "GET", route))[field] != value:
                await asyncio.sleep(0.01)

    async def test_routes_pause_resume_counts_and_redacted_errors(self):
        async with self.backend() as (client, queue):
            self.assertEqual(await self.request(client, "GET", "/counts"), {
                "pending": 0, "processing": 0, "completed": 0, "failed": 0,
            })
            self.assertFalse((await self.request(client, "GET", "/status"))["running"])
            job_id = await queue.enqueue(-100, 1, "private message fixture")
            self.classify.side_effect = GeminiError("rate_limit", 429, "private upstream error")
            self.assertTrue((await self.request(client, "POST", "/start"))["running"])
            await self.wait_for(client, "/status", "paused", True)
            stopped = await self.request(client, "POST", "/stop")
            self.assertFalse(stopped["running"])
            self.assertTrue(stopped["paused"])
            self.assertEqual((await self.request(client, "GET", "/counts"))["pending"], 1)
            async with self.sessions() as db:
                db.add(ClassificationJobError(
                    job_id=job_id, category="private category fixture", status="failed",
                    attempt=2, occurred_at=datetime.now(timezone.utc).replace(tzinfo=None),
                ))
                await db.commit()
            errors = await self.request(client, "GET", "/errors?limit=2")
            self.assertEqual([error["category"] for error in errors], ["unknown", "rate_limit"])
            self.assertEqual(set(errors[0]), {"category", "status", "attempt", "occurred_at"})
            self.assertNotIn("private", str(errors))
            self.assertEqual(len(await self.request(client, "GET", "/errors?limit=1")), 1)

        async with self.backend() as (client, queue):
            self.assertTrue((await self.request(client, "GET", "/status"))["paused"])
            await self.request(client, "POST", "/start")
            self.classify.side_effect = None
            self.assertFalse((await self.request(client, "POST", "/resume"))["paused"])
            await self.wait_for(client, "/counts", "completed", 1)

    async def test_settings_apply_to_running_worker_and_survive_restart(self):
        settings = {"concurrency": 3, "timeout": 1.25, "max_retries": 0}
        async with self.backend() as (client, queue):
            await self.request(client, "POST", "/start")
            self.assertEqual(await self.request(client, "PUT", "/settings", json=settings), settings)
            status = await self.request(client, "GET", "/status")
            self.assertTrue(status["running"])
            self.assertEqual(status["settings"], settings)
            self.assertEqual((queue.concurrency, queue.max_attempts), (3, 1))
            invalid = await client.put(PREFIX + "/settings", json=dict(settings, concurrency=0))
            self.assertEqual(invalid.status_code, 422)
            self.classify.side_effect = GeminiError("unavailable", 503, "test only")
            await queue.enqueue(-100, 1, "synthetic job")
            await self.wait_for(client, "/counts", "failed", 1)
            self.classify.assert_called_once_with("synthetic job", timeout_ms=1250)

        self.assertFalse(queue.running)
        async with self.backend() as (client, queue):
            status = await self.request(client, "GET", "/status")
            self.assertEqual(status, {"running": False, "paused": False, "settings": settings})

    async def test_coordinator_manages_registered_workers_without_autostart(self):
        coordinator = main.account_coordinator
        async with self.backend() as (client, queue):
            self.assertFalse(queue.running)
            self.assertFalse(main.channel_monitor.running)
            with self.assertRaises(KeyError):
                await coordinator.start_background_worker("unknown")
            with patch.object(coordinator, "start_background_worker",
                              wraps=coordinator.start_background_worker) as start:
                state = await self.request(client, "POST", "/start")
                self.assertTrue(state["running"])
                start.assert_awaited_once_with("classification")
            with patch.object(coordinator, "stop_background_worker",
                              wraps=coordinator.stop_background_worker) as stop:
                state = await self.request(client, "POST", "/stop")
                self.assertFalse(state["running"])
                stop.assert_awaited_once_with("classification")
        with self.assertRaises(KeyError):
            await coordinator.start_background_worker("classification")

    async def test_coordinator_queue_claims_each_task_once_and_preserves_history(self):
        coordinator = main.account_coordinator
        async with self.backend():
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                low = await coordinator.enqueue_task(db, "sync", priority=1)
                high = await coordinator.enqueue_task(db, "sync", priority=10)
                tied = await coordinator.enqueue_task(db, "sync", priority=10)
                self.assertIsNone(high.started_at)
                self.assertFalse(await coordinator.finish_task(db, high.id, attempt=0, success=True))
                first = await coordinator.claim_task(db)
                self.assertEqual(first.id, high.id)
                self.assertGreaterEqual(first.started_at, first.created_at)

            async def claim():
                async with self.sessions() as db:
                    task = await coordinator.claim_task(db)
                    return (task.id, task.account_id) if task else None

            results = await asyncio.gather(claim(), claim(), claim())
            self.assertEqual(first.account_id, 1)
            self.assertCountEqual(results, [(tied.id, 2), None, None])
            async with self.sessions() as db:
                self.assertTrue(await coordinator.finish_task(db, first.id, attempt=first.attempts, success=True))
                self.assertFalse(await coordinator.finish_task(db, first.id, attempt=first.attempts, success=False))
                released = await coordinator.claim_task(db)
                self.assertEqual((released.id, released.account_id), (low.id, 1))
                self.assertTrue(await coordinator.finish_task(db, low.id, attempt=released.attempts, success=False))

        async with self.backend():
            async with self.sessions() as db:
                self.assertIsNone(await coordinator.claim_task(db))
                completed = await db.get(CoordinatorTask, high.id)
                failed = await db.get(CoordinatorTask, low.id)
                self.assertEqual((completed.task_type, completed.status), ("sync", "completed"))
                self.assertEqual(failed.status, "failed")
                self.assertGreaterEqual(completed.finished_at, completed.started_at)

    async def test_coordinator_deduplicates_concurrent_enqueues_and_retries_of_completed_tasks(self):
        coordinator = main.account_coordinator
        async with self.backend():
            await self.seed_chat_accounts()

            async def enqueue():
                async with self.sessions() as db:
                    task = await coordinator.enqueue_task(db, "sync", dedupe_key="synthetic-sync-1")
                    return task.id

            first, second, third = await asyncio.gather(enqueue(), enqueue(), enqueue())
            self.assertEqual((second, third), (first, first))
            async with self.sessions() as db:
                claimed = await coordinator.claim_task(db)
                self.assertEqual(claimed.id, first)
                self.assertTrue(await coordinator.finish_task(db, first, attempt=claimed.attempts, success=True))
            self.assertEqual(await enqueue(), first)
            async with self.sessions() as db:
                self.assertIsNone(await coordinator.claim_task(db))

    async def test_coordinator_task_priorities_merge_and_apply_to_new_tasks(self):
        coordinator = main.account_coordinator
        route = "/api/coordinator/settings"
        async with self.backend(automation_on=False) as (client, _):
            async with self.sessions() as db:
                before = await coordinator.enqueue_task(db, "sync")
            updated = await asyncio.gather(
                client.put(route, json={"task_priorities": {"inbound": 20, "publication": -10}}),
                client.put(route, json={"task_priorities": {"sync": 10, "monitoring": 5}}),
            )
            self.assertTrue(all(response.status_code == 200 for response in updated))
            self.assertEqual((await client.put(route, json={"requireApproval": True})).status_code, 200)
            invalid = await client.put(route, json={"task_priorities": {"sync": "100"}})
            self.assertEqual(invalid.status_code, 422)

        async with self.backend(automation_on=False) as (client, _):
            settings = (await client.get(route)).json()
            self.assertEqual(settings["task_priorities"], {
                "inbound": 20, "publication": -10, "sync": 10, "monitoring": 5, "ai_analysis": 0,
            })
            self.assertFalse(settings["enabled"])
            async with self.sessions() as db:
                after = await coordinator.enqueue_task(db, "sync")
                self.assertEqual((before.priority, after.priority), (0, 10))

    async def test_coordinator_bounds_queue_and_running_tasks_under_contention(self):
        coordinator = main.account_coordinator
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            response = await client.put("/api/coordinator/settings", json={"task_queue_limit": 2, "task_concurrency": 1})
            self.assertEqual(response.status_code, 200)

            async def enqueue(key):
                async with self.sessions() as db:
                    try:
                        return (await coordinator.enqueue_task(db, "sync", dedupe_key=key)).id
                    except CoordinatorQueueFull:
                        return None

            keys = [f"synthetic-{i}" for i in range(5)]
            results = await asyncio.gather(*(enqueue(key) for key in keys))
            accepted = [(key, task_id) for key, task_id in zip(keys, results) if task_id is not None]
            self.assertEqual(len(accepted), 2)
            accepted_key, accepted_id = accepted[0]
            self.assertEqual(await enqueue(accepted_key), accepted_id)

            async def claim():
                async with self.sessions() as db:
                    task = await coordinator.claim_task(db)
                    return task.id if task else None

            claims = await asyncio.gather(claim(), claim(), claim())
            running = [task_id for task_id in claims if task_id is not None]
            self.assertEqual(len(running), 1)
            self.assertIsNone(await enqueue("overflow"))
            async with self.sessions() as db:
                self.assertTrue(await coordinator.finish_task(db, running[0], attempt=1, success=True))
            self.assertIsNotNone(await enqueue("after-completion"))
            self.assertIsNotNone(await claim())

    async def test_coordinator_retries_temporary_failures_on_same_account_with_attempt_guards(self):
        coordinator = main.account_coordinator
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            self.assertEqual((await client.put("/api/coordinator/settings", json={"task_max_retries": 1})).status_code, 200)
            async with self.sessions() as db:
                task = await coordinator.enqueue_task(db, "sync")
                claimed = await coordinator.claim_task(db)
                self.assertEqual((claimed.account_id, claimed.attempts), (1, 1))
                self.assertTrue(await coordinator.fail_task(db, task.id, attempt=1, error=TimeoutError("synthetic secret")))
                self.assertIsNone(await coordinator.claim_task(db))
                await db.refresh(task)
                self.assertEqual((task.status, task.last_error), ("pending", "timeout"))
                self.assertGreater(task.available_at, task.started_at)
                task.available_at = task.created_at
                await db.commit()

            self.assertEqual((await client.patch("/api/accounts/1/enabled", json={"enabled": False})).status_code, 200)
            async with self.sessions() as db:
                self.assertIsNone(await coordinator.claim_task(db))
            self.assertEqual((await client.patch("/api/accounts/1/enabled", json={"enabled": True})).status_code, 200)
            async with self.sessions() as db:
                retried = await coordinator.claim_task(db)
                self.assertEqual((retried.id, retried.account_id, retried.attempts), (task.id, 1, 2))
                self.assertFalse(await coordinator.finish_task(db, task.id, attempt=1, success=True))
                self.assertTrue(await coordinator.fail_task(db, task.id, attempt=2, error=TimeoutError()))
                self.assertIsNone(await coordinator.claim_task(db))
                await db.refresh(retried)
                self.assertEqual((retried.status, retried.last_error), ("failed", "timeout"))

    async def test_coordinator_stops_claiming_after_unknown_rate_limit_and_restart(self):
        from telegram_service import DialogSyncError

        coordinator = main.account_coordinator
        async with self.backend():
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                task = await coordinator.enqueue_task(db, "sync", priority=10)
                await coordinator.enqueue_task(db, "sync")
                claimed = await coordinator.claim_task(db)
                self.assertEqual(claimed.id, task.id)
                error = DialogSyncError("rate_limit", 90)
                self.assertTrue(await coordinator.fail_task(db, task.id, attempt=claimed.attempts, error=error))
                self.assertIsNone(await coordinator.claim_task(db))

        async with self.backend():
            async with self.sessions() as db:
                pause = await db.get(CoordinatorControl, 1)
                self.assertEqual(pause.pause_reason, "rate_limit")
                self.assertGreater(pause.paused_until, datetime.now(timezone.utc).replace(tzinfo=None))
                self.assertIsNone(await coordinator.claim_task(db))

    async def test_coordinator_task_activity_retains_metadata_for_each_attempt(self):
        coordinator = main.account_coordinator
        route = "/api/coordinator/task-activity"
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                task = await coordinator.enqueue_task(db, "sync")
                first = await coordinator.claim_task(db)
                self.assertTrue(await coordinator.fail_task(db, task.id, attempt=first.attempts,
                                                            error=TimeoutError("hidden synthetic text")))
                await db.refresh(task)
                task.available_at = task.created_at
                await db.commit()
                second = await coordinator.claim_task(db)
                self.assertTrue(await coordinator.finish_task(db, task.id, attempt=second.attempts, success=True))
                self.assertFalse(await coordinator.finish_task(db, task.id, attempt=second.attempts, success=True))

        async with self.backend() as (client, _):
            response = await client.get(route)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("hidden synthetic text", response.text)
            entries = response.json()
            self.assertEqual([(item["status"], item["error_category"]) for item in entries],
                             [("completed", None), ("retry", "timeout")])
            self.assertEqual([item["attempt"] for item in entries], [2, 1])
            for item in entries:
                self.assertEqual((item["task_id"], item["task_type"], item["account_id"]), (task.id, "sync", 1))
                self.assertGreaterEqual(item["duration_ms"], 0)
            self.assertEqual((await client.get(route, params={"limit": 1})).json(), entries[:1])

    async def test_coordinator_assigns_tasks_only_with_role_access_and_operation_permission(self):
        coordinator = main.account_coordinator
        chat_id = -1000000000042
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            monitor = self.dialog_client([self.synthetic_channel()])
            recruiter = self.dialog_client([self.synthetic_channel(admin_rights=ChatAdminRights(post_messages=True))])
            with patch("telegram_service.TelegramClient", side_effect=[monitor, recruiter]):
                for account_id in (1, 2):
                    response = await client.post(f"/api/accounts/{account_id}/chats/sync")
                    self.assertEqual(response.status_code, 200)
            async with self.sessions() as db:
                publication = await coordinator.enqueue_task(db, "publication", chat_id=chat_id, priority=8)
                monitor_task = await coordinator.enqueue_task(db, "monitoring", chat_id=chat_id, priority=7)
                self.assertIsNone(await coordinator.claim_task(db))

            prefix = f"/api/chats/{chat_id}/permissions"
            self.assertEqual((await client.put(prefix + "/monitoring", json={"allowed": True})).status_code, 200)
            async with self.sessions() as db:
                picked = await coordinator.claim_task(db)
                self.assertEqual((picked.id, picked.account_id), (monitor_task.id, 1))
                self.assertIsNone(await coordinator.claim_task(db))

            self.assertEqual((await client.put(prefix + "/recruiting_publication", json={"allowed": True})).status_code, 200)
            self.assertEqual((await client.patch("/api/accounts/2/enabled", json={"enabled": False})).status_code, 200)
            async with self.sessions() as db:
                self.assertIsNone(await coordinator.claim_task(db))
            self.assertEqual((await client.patch("/api/accounts/2/enabled", json={"enabled": True})).status_code, 200)
            async with self.sessions() as db:
                picked = await coordinator.claim_task(db)
                self.assertEqual((picked.id, picked.account_id), (publication.id, 2))

    async def test_coordinator_api_controls_dispatch_and_reports_task_state(self):
        coordinator = main.account_coordinator
        base = "/api/coordinator"
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            origin = "http://127.0.0.1:5173"
            preflight = await client.options(base + "/start", headers={
                "Origin": origin, "Access-Control-Request-Method": "POST",
            })
            self.assertEqual(preflight.headers.get("access-control-allow-origin"), origin)
            self.assertFalse((await client.get(base + "/status")).json()["running"])
            async with self.sessions() as db:
                task = await coordinator.enqueue_task(db, "sync")
                unsupported = await coordinator.enqueue_task(db, "inbound", priority=20)
            self.assertTrue((await client.post(base + "/pause")).json()["paused"])

            telegram = self.dialog_client([self.synthetic_channel()])
            with patch("telegram_service.TelegramClient", return_value=telegram) as factory:
                started = (await client.post(base + "/start")).json()
                self.assertTrue(started["running"])
                self.assertTrue(started["paused"])
                self.assertEqual(started["tasks"]["pending"], 2)
                factory.assert_not_called()
                resumed = (await client.post(base + "/resume")).json()
                self.assertFalse(resumed["paused"])
                async with asyncio.timeout(5):
                    while (await client.get(base + "/stats")).json()["completed"] != 1:
                        await asyncio.sleep(0.02)
                factory.assert_called_once()
                telegram.disconnect.assert_awaited_once()

            completed = (await client.get(base + "/tasks", params={"status": "completed"})).json()
            self.assertEqual([(entry["id"], entry["account_id"], entry["attempts"]) for entry in completed],
                             [(task.id, 1, 1)])
            pending = (await client.get(base + "/tasks", params={"status": "pending"})).json()
            self.assertEqual([entry["id"] for entry in pending], [unsupported.id])
            self.assertFalse((await client.post(base + "/stop")).json()["running"])

        async with self.backend() as (client, _):
            state = (await client.get(base + "/status")).json()
            self.assertFalse(state["running"])
            self.assertEqual(state["tasks"]["completed"], 1)

    async def test_coordinator_resume_rejects_unexpired_rate_limit(self):
        base = "/api/coordinator"
        async with self.backend() as (client, _):
            async with self.sessions() as db:
                db.add(CoordinatorControl(id=1, pause_reason="rate_limit", paused_until=datetime(2099, 1, 1)))
                await db.commit()
            self.assertEqual((await client.post(base + "/resume")).status_code, 409)
            self.assertEqual((await client.get(base + "/status")).json()["pause_reason"], "rate_limit")
            async with self.sessions() as db:
                pause = await db.get(CoordinatorControl, 1)
                pause.paused_until = datetime(2000, 1, 1)
                await db.commit()
            self.assertFalse((await client.post(base + "/resume")).json()["paused"])

    async def test_schedule_survives_restart_and_enqueues_each_due_occurrence_atomically(self):
        route = "/api/coordinator/schedules"
        coordinator = main.account_coordinator
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            created = await client.post(route, json={"task_type": "sync", "run_at": "2000-01-01T09:00:00+02:00"})
            self.assertEqual(created.status_code, 201)
            schedule = created.json()
            self.assertFalse(schedule["enabled"])
            self.assertEqual(schedule["next_run_at"], "2000-01-01T07:00:00Z")
            invalid = await client.post(route, json={"task_type": "sync", "run_at": "2000-01-01T09:00:00"})
            self.assertEqual(invalid.status_code, 422)

        async def schedule_due():
            async with self.sessions() as db:
                return await coordinator.schedule_due_task(db, ("sync",))

        async with self.backend() as (client, _):
            self.assertEqual((await client.get(route)).json(), [schedule])
            self.assertFalse(await schedule_due())
            schedule_route = f"{route}/{schedule['id']}"
            self.assertEqual((await client.patch(schedule_route, json={"enabled": True})).status_code, 200)
            self.assertEqual((await client.put("/api/coordinator/settings", json={"task_queue_limit": 1})).status_code, 200)
            async with self.sessions() as db:
                await coordinator.enqueue_task(db, "sync")
            self.assertFalse(await schedule_due())
            self.assertEqual((await client.get(route)).json()[0]["next_run_at"], schedule["next_run_at"])
            async with self.sessions() as db:
                task = await coordinator.claim_task(db)
                await coordinator.finish_task(db, task.id, attempt=task.attempts, success=True)
            results = await asyncio.gather(schedule_due(), schedule_due(), schedule_due())
            self.assertCountEqual(results, [True, False, False])
            planned = (await client.get(route)).json()[0]
            self.assertIsNone(planned["next_run_at"])
            self.assertFalse(planned["enabled"])
            self.assertIsNotNone(planned["last_run_at"])
            self.assertEqual((await client.patch(schedule_route, json={"enabled": True})).status_code, 409)
            self.assertEqual((await client.get("/api/coordinator/stats")).json()["pending"], 1)

    async def test_coordinator_dispatch_runs_due_recurring_schedule_only_when_started(self):
        base = "/api/coordinator"
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            created = await client.post(base + "/schedules", json={
                "task_type": "sync", "run_at": "2000-01-01T07:00:00Z", "interval_seconds": 3600, "enabled": True,
            })
            self.assertEqual(created.status_code, 201)
            self.assertEqual((await client.get(base + "/stats")).json()["pending"], 0)
            telegram = self.dialog_client([self.synthetic_channel()])
            with patch("telegram_service.TelegramClient", return_value=telegram) as factory:
                self.assertTrue((await client.post(base + "/start")).json()["running"])
                async with asyncio.timeout(5):
                    while (await client.get(base + "/stats")).json()["completed"] != 1:
                        await asyncio.sleep(0.03)
                self.assertFalse((await client.post(base + "/stop")).json()["running"])
                factory.assert_called_once()
            schedule = (await client.get(base + "/schedules")).json()[0]
            self.assertTrue(schedule["enabled"])
            self.assertGreater(schedule["next_run_at"], schedule["last_run_at"])

    async def test_roleless_explicit_sync_schedule_keeps_account(self):
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            response = await client.post("/api/coordinator/schedules", json={
                "task_type": "sync", "account_id": 3, "run_at": "2000-01-01T07:00:00Z", "enabled": True,
            })
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["account_id"], 3)
            async with self.sessions() as db:
                coordinator = main.account_coordinator
                self.assertTrue(await coordinator.schedule_due_task(db, ("sync",)))
                task = await coordinator.claim_task(db, ("sync",))
                self.assertTrue(task.targeted)
                self.assertEqual(task.account_id, 3)

    async def test_account_work_hours_persist_and_apply_in_local_timezone(self):
        coordinator = main.account_coordinator
        route = "/api/accounts/1/work-hours"
        hours = {"timezone": "Europe/Kyiv", "windows": [{"weekday": 0, "start": "22:00", "end": "02:00"}]}
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            self.assertIsNone((await client.get(route)).json())
            invalid = await client.put(route, json={**hours, "timezone": "Invalid/Zone"})
            self.assertEqual(invalid.status_code, 422)
            invalid = await client.put(route, json={**hours, "windows": [{"weekday": 0, "start": "25:00", "end": "02:00"}]})
            self.assertEqual(invalid.status_code, 422)
            self.assertEqual((await client.put(route, json=hours)).json(), hours)

        async with self.backend() as (client, _):
            self.assertEqual((await client.get(route)).json(), hours)
            with patch("coordinator_service.datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 7, 7, 0, 0, tzinfo=timezone.utc)
                async with self.sessions() as db:
                    first = await coordinator.enqueue_task(db, "sync")
                    claimed = await coordinator.claim_task(db)
                    self.assertEqual((claimed.id, claimed.account_id), (first.id, 2))

                clock.now.return_value = datetime(2026, 7, 6, 22, 30, tzinfo=timezone.utc)
                async with self.sessions() as db:
                    second = await coordinator.enqueue_task(db, "sync")
                    claimed = await coordinator.claim_task(db)
                    self.assertEqual((claimed.id, claimed.account_id), (second.id, 1))
                    self.assertTrue(await coordinator.finish_task(db, first.id, attempt=1, success=True))
                    self.assertTrue(await coordinator.finish_task(db, second.id, attempt=1, success=True))

                clock.now.return_value = datetime(2026, 1, 5, 23, 30, tzinfo=timezone.utc)
                async with self.sessions() as db:
                    winter = await coordinator.enqueue_task(db, "sync")
                    claimed = await coordinator.claim_task(db)
                    self.assertEqual((claimed.id, claimed.account_id), (winter.id, 1))
            self.assertEqual((await client.delete(route)).status_code, 204)
            self.assertIsNone((await client.get(route)).json())

    async def test_role_work_hours_are_inherited_and_can_be_overridden(self):
        coordinator = main.account_coordinator
        group = "/api/coordinator/role-work-hours/monitoring"
        individual = "/api/accounts/1/work-hours"
        closed = {"timezone": "Europe/Kyiv", "windows": []}
        opened = {"timezone": "Europe/Kyiv", "windows": [{"weekday": 0, "start": "10:00", "end": "16:00"}]}
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            self.assertIsNone((await client.get(group)).json())
            self.assertEqual((await client.put(group, json=closed)).json(), closed)

        async with self.backend() as (client, _):
            self.assertEqual((await client.get(group)).json(), closed)

            async def claim_and_finish():
                async with self.sessions() as db:
                    await coordinator.enqueue_task(db, "sync")
                    claimed = await coordinator.claim_task(db)
                    self.assertTrue(await coordinator.finish_task(db, claimed.id, attempt=claimed.attempts, success=True))
                    return claimed.account_id

            with patch("coordinator_service.datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
                self.assertEqual(await claim_and_finish(), 2)
                self.assertEqual((await client.put(individual, json=opened)).json(), opened)
                self.assertEqual(await claim_and_finish(), 1)
                self.assertEqual((await client.delete(individual)).status_code, 204)
                self.assertEqual(await claim_and_finish(), 2)
                self.assertEqual((await client.delete(group)).status_code, 204)
                self.assertEqual(await claim_and_finish(), 1)

    async def test_account_sync_schedule_targets_one_account_and_respects_disable(self):
        route = "/api/accounts/2/sync-schedule"
        coordinator = main.account_coordinator
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            self.assertIsNone((await client.get(route)).json())
            response = await client.put(route, json={"interval_minutes": 15})
            self.assertEqual(response.status_code, 200)
            created = response.json()
            self.assertEqual((created["account_id"], created["interval_seconds"], created["enabled"]), (2, 900, False))
            roleless = await client.put("/api/accounts/3/sync-schedule", json={"interval_minutes": 15, "enabled": True})
            self.assertEqual(roleless.status_code, 200)
            self.assertTrue(roleless.json()["enabled"])
            rejected = await client.put("/api/accounts/4/sync-schedule", json={"interval_minutes": 15, "enabled": True})
            self.assertEqual(rejected.status_code, 409)

        async with self.backend() as (client, _):
            self.assertEqual((await client.get(route)).json(), created)

            async def make_due():
                async with self.sessions() as db:
                    schedule = await db.get(CoordinatorSchedule, created["id"])
                    schedule.next_run_at = datetime(2000, 1, 1)
                    await db.commit()
                    return await coordinator.schedule_due_task(db, ("sync",))

            self.assertFalse(await make_due())
            self.assertTrue((await client.put(route, json={"interval_minutes": 15, "enabled": True})).json()["enabled"])
            self.assertTrue(await make_due())
            self.assertFalse(await make_due())
            self.assertFalse((await client.put(route, json={"interval_minutes": 15, "enabled": False})).json()["enabled"])
            async with self.sessions() as db:
                self.assertIsNone(await coordinator.claim_task(db))
            self.assertTrue((await client.put(route, json={"interval_minutes": 30, "enabled": True})).json()["enabled"])
            async with self.sessions() as db:
                assigned = await coordinator.claim_task(db)
                self.assertEqual((assigned.account_id, assigned.schedule_id, assigned.targeted), (2, created["id"], True))
            saved = (await client.get(route)).json()
            self.assertEqual((saved["id"], saved["interval_seconds"]), (created["id"], 1800))

    async def test_coordinator_monitors_multiple_accounts_without_duplicate_reads_or_posts(self):
        coordinator = main.account_coordinator
        first_id, second_id = -1000000000042, -1000000000043
        base = "/api/coordinator"
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            changed = await client.patch("/api/accounts/2/role", json={"role": "monitoring", "expected_role": "recruiting"})
            self.assertEqual(changed.status_code, 200)
            first = self.synthetic_channel(username="first_source")
            second = Channel(id=43, title="Second source", photo=ChatPhotoEmpty(), date=None, megagroup=True)
            with patch("telegram_service.TelegramClient", side_effect=[
                self.dialog_client([first]), self.dialog_client([first, second]),
            ]):
                for account_id in (1, 2):
                    self.assertEqual((await client.post(f"/api/accounts/{account_id}/chats/sync")).status_code, 200)
            for chat_id in (first_id, second_id):
                permission = f"/api/chats/{chat_id}/permissions/monitoring"
                self.assertEqual((await client.put(permission, json={"allowed": True})).status_code, 200)
            async with self.sessions() as db:
                await coordinator.enqueue_task(db, "monitoring", priority=10, chat_id=first_id)
                await coordinator.enqueue_task(db, "monitoring", priority=9, chat_id=first_id)
                await coordinator.enqueue_task(db, "monitoring", priority=8, chat_id=second_id)

            second_started = asyncio.Event()

            async def posts(phone, channel, **options):
                self.assertEqual(options["expected_chat_id"], channel)
                if channel == second_id:
                    second_started.set()
                else:
                    await second_started.wait()
                return [{"id": 7, "chat_id": channel, "text": "Synthetic message"}]

            async def run_until(count):
                self.assertTrue((await client.post(base + "/start")).json()["running"])
                async with asyncio.timeout(5):
                    while (await client.get(base + "/stats")).json()["completed"] != count:
                        await asyncio.sleep(0.03)
                self.assertFalse((await client.post(base + "/stop")).json()["running"])

            with patch("monitor_service.get_channel_posts", side_effect=posts) as fetch:
                await run_until(3)
                calls = [(call.kwargs["phone"], call.kwargs["channel"]) for call in fetch.await_args_list]
                self.assertCountEqual(calls, [("000001", first_id), ("000002", second_id)])
                self.assertEqual((await client.patch("/api/accounts/1/enabled", json={"enabled": False})).status_code, 200)
                async with self.sessions() as db:
                    previous = await db.get(TelegramChatMonitorState, first_id)
                    previous.last_scanned_at = datetime(2000, 1, 1)
                    await db.commit()
                    await coordinator.enqueue_task(db, "monitoring", chat_id=first_id)
                await run_until(4)
                self.assertEqual((fetch.await_args.kwargs["phone"], fetch.await_args.kwargs["channel"]), ("000002", first_id))
            async with self.sessions() as db:
                rows = (await db.execute(select(MonitoredPost.telegram_chat_id, MonitoredPost.post_id))).all()
                self.assertCountEqual(rows, [(first_id, 7), (second_id, 7)])

    async def test_monitor_rejects_a_mismatched_telegram_peer_before_reading_messages(self):
        expected = -1000000000043
        telegram = self.dialog_client([])
        telegram.get_entity = AsyncMock(return_value=self.synthetic_channel())
        telegram.iter_messages = Mock()
        with patch("telegram_service.TelegramClient", return_value=telegram):
            with self.assertRaisesRegex(ValueError, "identity changed"):
                await main.get_channel_posts("000001", expected, include_chat_id=True, expected_chat_id=expected)
        telegram.get_entity.assert_awaited_once_with(expected)
        telegram.iter_messages.assert_not_called()
        telegram.disconnect.assert_awaited_once()

    async def test_coordinator_analysis_uses_existing_queue_and_rechecks_source_permission(self):
        coordinator = main.account_coordinator
        base = "/api/coordinator"
        authorized, withheld = -1000000000042, -1000000000043
        async with self.backend() as (client, queue):
            await self.seed_chat_accounts()
            second = Channel(id=43, title="Unapproved source", photo=ChatPhotoEmpty(), date=None, megagroup=True)
            telegram = self.dialog_client([self.synthetic_channel(), second])
            with patch("telegram_service.TelegramClient", return_value=telegram):
                self.assertEqual((await client.post("/api/accounts/1/chats/sync")).status_code, 200)
            async with self.sessions() as db:
                tracked = TelegramChannel(username="approved_source", telegram_chat_id=authorized)
                db.add(tracked)
                await db.flush()
                db.add(MonitoredPost(channel_id=tracked.id, post_id=7, text="Synthetic opt-in",
                                     telegram_chat_id=authorized))
                await db.commit()
                await coordinator.enqueue_task(db, "ai_analysis", chat_id=authorized)
                await coordinator.enqueue_task(db, "ai_analysis", chat_id=withheld)
            await self.request(client, "PUT", "/auto-analysis", json={
                "enabled": True, "allowed_chat_ids": [authorized, withheld],
            })
            route = f"/api/chats/{authorized}/permissions/ai_analysis"
            self.assertEqual((await client.put(route, json={"allowed": True})).status_code, 200)
            self.assertTrue((await client.post(base + "/start")).json()["running"])
            await self.wait_for(client, "/counts", "completed", 1)
            self.classify.assert_called_once()
            async with self.sessions() as db:
                await coordinator.enqueue_task(db, "ai_analysis", chat_id=authorized)
            async with asyncio.timeout(10):
                while (await client.get(base + "/stats")).json()["completed"] != 2:
                    await asyncio.sleep(0.06)
            self.classify.assert_called_once()
            self.assertEqual((await client.get(base + "/stats")).json()["pending"], 1)

            self.assertEqual((await client.put(route, json={"allowed": False})).status_code, 200)
            job_id = await queue.enqueue(authorized, 8, "Revoked synthetic text", catalog_permission_required=True)
            await self.wait_for(client, "/counts", "pending", 1)
            self.assertFalse((await client.post(base + "/stop")).json()["running"])
            self.assertFalse(queue.running)
            self.classify.assert_called_once()
            async with self.sessions() as db:
                job = await db.get(ClassificationJob, job_id)
                self.assertEqual((job.status, job.attempts), ("pending", 0))

    async def test_coordinator_recovers_interrupted_read_tasks_without_repeating_publications(self):
        coordinator = main.account_coordinator
        base = "/api/coordinator"
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            prior = self.dialog_client([self.synthetic_channel()])
            with patch("telegram_service.TelegramClient", return_value=prior):
                self.assertEqual((await client.post("/api/accounts/1/chats/sync")).status_code, 200)
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            async with self.sessions() as db:
                sync = CoordinatorTask(task_type="sync", status="running", priority=5, account_id=1,
                                       attempts=1, created_at=now, started_at=now)
                publication = CoordinatorTask(task_type="publication", status="running", priority=0, account_id=2,
                                              attempts=1, created_at=now, started_at=now)
                db.add_all([sync, publication, CoordinatorDispatchLease(id=1, owner="other-process", heartbeat_at=now)])
                await db.commit()
            with patch("telegram_service.TelegramClient") as factory:
                denied = await client.post(base + "/start")
                self.assertEqual(denied.status_code, 409)
                factory.assert_not_called()

        async with self.backend() as (client, _):
            async with self.sessions() as db:
                lease = await db.get(CoordinatorDispatchLease, 1)
                lease.heartbeat_at = datetime(2000, 1, 1)
                await db.commit()
            refreshed = self.dialog_client([self.synthetic_channel()])
            with patch("telegram_service.TelegramClient", return_value=refreshed) as factory:
                self.assertTrue((await client.post(base + "/start")).json()["running"])
                async with asyncio.timeout(10):
                    while (await client.get(base + "/stats")).json()["completed"] != 1:
                        await asyncio.sleep(0.04)
                self.assertFalse((await client.post(base + "/stop")).json()["running"])
                factory.assert_called_once()
            activity = (await client.get(base + "/task-activity")).json()
            self.assertCountEqual([(entry["task_id"], entry["status"], entry["error_category"]) for entry in activity], [
                (sync.id, "retry", "interrupted"), (sync.id, "completed", None),
                (publication.id, "failed", "interrupted"),
            ])
            async with self.sessions() as db:
                self.assertIsNone(await db.get(CoordinatorDispatchLease, 1))
                self.assertEqual((await db.get(CoordinatorTask, sync.id)).attempts, 2)
                self.assertEqual(len((await db.scalars(select(TelegramChat))).all()), 1)

    async def test_emergency_stop_blocks_automatic_workers_and_stays_latched_after_restart(self):
        base = "/api/coordinator"
        coordinator = main.account_coordinator
        async with self.backend(automation_on=False) as (client, queue):
            await self.seed_chat_accounts()
            state = (await client.get(base + "/status")).json()
            self.assertEqual(state["automation"], {"enabled": False, "emergency_stopped": False})
            self.assertEqual((await client.post(base + "/start")).status_code, 409)
            self.assertEqual((await client.post(PREFIX + "/start")).status_code, 409)
            self.assertEqual((await client.put(base + "/automation", json={"enabled": True})).status_code, 200)
            self.assertTrue((await client.post(base + "/start")).json()["running"])
            self.assertTrue((await self.request(client, "POST", "/start"))["running"])
            paused = (await client.post(base + "/pause")).json()
            self.assertTrue(paused["paused"])
            self.assertFalse(queue.running)
            self.assertEqual((await client.post("/api/monitor/start", json={"account_id": 1, "channel_ids": [1]})).status_code, 409)

            with patch("telegram_service.TelegramClient") as telegram:
                async with self.sessions() as db:
                    await coordinator.enqueue_task(db, "sync")
                latched = (await client.post(base + "/emergency-stop")).json()
                self.assertEqual(latched["automation"], {"enabled": False, "emergency_stopped": True})
                self.assertFalse(latched["running"])
                self.assertFalse(queue.running)
                self.assertEqual((await client.post(base + "/resume")).status_code, 200)
                self.assertEqual((await client.post(base + "/start")).status_code, 409)
                async with self.sessions() as db:
                    self.assertIsNone(await coordinator.claim_task(db))
                telegram.assert_not_called()

        async with self.backend(automation_on=False) as (client, _):
            self.assertEqual((await client.put(base + "/automation", json={"enabled": True})).status_code, 409)
            self.assertEqual((await client.put(base + "/settings", json={"enabled": True})).status_code, 409)
            cleared = (await client.post(base + "/reset-emergency")).json()
            self.assertEqual(cleared["automation"], {"enabled": False, "emergency_stopped": False})
            self.assertEqual((await client.post(base + "/start")).status_code, 409)

    async def test_scheduler_respects_persisted_pause_hours_and_one_shot_after_restart(self):
        base = "/api/coordinator"
        schedule_url = base + "/schedules"
        group_hours = {"timezone": "Europe/Kyiv", "windows": [{"weekday": 0, "start": "22:00", "end": "02:00"}]}
        override = {"timezone": "Europe/Kyiv", "windows": [{"weekday": 1, "start": "03:00", "end": "04:00"}]}
        telegram = self.dialog_client([self.synthetic_channel()])
        with (
            patch("coordinator_service.datetime", wraps=datetime) as clock,
            patch("telegram_service.TelegramClient", return_value=telegram) as factory,
        ):
            clock.now.return_value = datetime(2026, 7, 7, 0, 10, tzinfo=timezone.utc)
            async with self.backend() as (client, _):
                await self.seed_chat_accounts()
                self.assertEqual((await client.patch("/api/accounts/2/enabled", json={"enabled": False})).status_code, 200)
                self.assertEqual((await client.put(base + "/role-work-hours/monitoring", json=group_hours)).status_code, 200)
                created = await client.post(schedule_url, json={
                    "task_type": "sync", "run_at": "2026-07-07T03:00:00+03:00", "enabled": True,
                })
                self.assertEqual(created.status_code, 201)
                self.assertTrue((await client.post(base + "/pause")).json()["paused"])
                self.assertTrue((await client.post(base + "/start")).json()["running"])
                await asyncio.sleep(0.6)
                self.assertEqual((await client.get(base + "/stats")).json()["pending"], 0)
                factory.assert_not_called()

            async with self.backend() as (client, _):
                state = (await client.get(base + "/status")).json()
                self.assertTrue(state["running"])
                self.assertTrue(state["paused"])
                self.assertEqual((await client.get(schedule_url)).json(), [created.json()])
                self.assertEqual((await client.get(base + "/stats")).json()["pending"], 0)
                factory.assert_not_called()
                self.assertFalse((await client.post(base + "/resume")).json()["paused"])
                async with asyncio.timeout(8):
                    while (await client.get(base + "/stats")).json()["pending"] != 1:
                        await asyncio.sleep(0.06)
                factory.assert_not_called()
                self.assertEqual((await client.put("/api/accounts/1/work-hours", json=override)).status_code, 200)
                async with asyncio.timeout(8):
                    while (await client.get(base + "/stats")).json()["completed"] != 1:
                        await asyncio.sleep(0.06)
                self.assertFalse((await client.post(base + "/stop")).json()["running"])
                factory.assert_called_once()

            async with self.backend() as (client, _):
                self.assertFalse((await client.get(base + "/status")).json()["running"])
                remaining = (await client.get(schedule_url)).json()[0]
                self.assertIsNone(remaining["next_run_at"])
                self.assertFalse(remaining["enabled"])
                self.assertEqual((await client.get(base + "/stats")).json()["completed"], 1)
                factory.assert_called_once()

    async def test_vacancy_catalog_verifies_current_records_and_rechecks_edits(self):
        route = "/api/vacancies"
        fixture = {
            "title": "Синтетична вакансія", "country": "Україна", "city": "Київ",
            "salary": "1000 EUR", "terms": "Умови тестового прикладу",
            "description": "Опис синтетичної вакансії", "source": "urn:test:vacancy-1",
            "valid_until": "2099-01-01",
        }
        async with self.backend() as (client, _):
            self.assertEqual((await client.post(route, json={**fixture, "source": " "})).status_code, 422)
            created = await client.post(route, json=fixture)
            self.assertEqual(created.status_code, 201)
            record = created.json()
            self.assertEqual((record["status"], record["verified_at"], record["current"]), ("draft", None, False))
            self.assertEqual((await client.post(route, json={**fixture, "title": " синтетична   вакансія "})).status_code, 409)
            vacancy = f"{route}/{record['id']}"
            verified = (await client.post(vacancy + "/verify", json={"expected_updated_at": record["updated_at"]})).json()
            self.assertTrue(verified["current"])
            self.assertIsNotNone(verified["verified_at"])
            self.assertEqual((await client.get(route, params={"status": "verified"})).json(), [verified])
            edited = (await client.put(vacancy, json={**fixture, "salary": None})).json()
            self.assertEqual((edited["status"], edited["salary"], edited["verified_at"]), ("draft", None, None))
            stale = await client.post(vacancy + "/verify", json={"expected_updated_at": verified["updated_at"]})
            self.assertEqual(stale.status_code, 409)
            expired = (await client.put(vacancy, json={**fixture, "valid_until": "2000-01-01"})).json()
            self.assertFalse(expired["current"])
            self.assertEqual((await client.post(vacancy + "/verify")).status_code, 409)
            archived = (await client.post(vacancy + "/archive")).json()
            self.assertEqual(archived["status"], "archived")
            self.assertEqual((await client.put(vacancy, json=fixture)).status_code, 409)
        async with self.backend() as (client, _):
            self.assertEqual((await client.get(vacancy)).json(), archived)

    async def test_vacancy_bulk_import_reports_invalid_rows_and_does_not_overwrite_duplicates(self):
        route = "/api/vacancies"
        fixture = {
            "title": "Монтажник", "country": "Польща", "city": "Краків",
            "description": "Синтетичний опис", "source": "urn:test:import-1", "valid_until": "2099-01-01",
        }
        async with self.backend() as (client, _):
            created = (await client.post(route, json=fixture)).json()
            verified = (await client.post(f"{route}/{created['id']}/verify")).json()
            second = {**fixture, "source": "urn:test:import-2"}
            imported = await client.post(route + "/import", json={"rows": [
                {**fixture, "title": " монтажник ", "salary": "changed"},
                second, {**second, "country": " ПОЛЬЩА "},
                {**second, "title": ""}, {"source": "urn:test:invalid-row"}, "bad row",
            ]})
            self.assertEqual(imported.status_code, 200)
            self.assertEqual(imported.json(), {"added": 1, "duplicates": 2, "invalid_rows": [
                {"row": 4, "fields": ["title"]},
                {"row": 5, "fields": ["country", "description", "title"]},
                {"row": 6, "fields": ["record"]},
            ]})
            self.assertEqual((await client.get(f"{route}/{created['id']}")).json(), verified)
            third = {**fixture, "source": "urn:test:import-3"}
            concurrent = await asyncio.gather(*(
                client.post(route + "/import", json={"rows": [third]}) for _ in range(3)
            ))
            self.assertEqual(sum(response.json()["added"] for response in concurrent), 1)
            self.assertEqual(sum(response.json()["duplicates"] for response in concurrent), 2)
        async with self.backend() as (client, _):
            self.assertEqual(len((await client.get(route)).json()), 3)

    async def test_publication_templates_store_edit_and_preview_vacancy_fields(self):
        route = "/api/publication-templates"
        async with self.backend() as (client, _):
            for body in ("{missing}", "{title!r}", "{title:>10}", "{title"):
                rejected = await client.post(route, json={"name": "Invalid template", "body": body})
                self.assertEqual(rejected.status_code, 422)
            vacancy = (await client.post("/api/vacancies", json={
                "title": "Монтажник", "country": "Польща", "description": "Умови {приклад}",
                "source": "urn:test:template",
            })).json()
            created = await client.post(route, json={"name": "Короткий", "body": "{title} · {country}\n{description}"})
            self.assertEqual(created.status_code, 201)
            template = created.json()
            entry = f"{route}/{template['id']}"
            payload = {"vacancy_id": vacancy["id"]}
            rendered = (await client.post(entry + "/preview", json=payload)).json()
            self.assertEqual(rendered, {"text": "Монтажник · Польща\nУмови {приклад}"})
            changed = (await client.put(entry, json={"name": "Розширений", "body": "{title}\nЗарплата {salary}"})).json()
            self.assertEqual(changed["id"], template["id"])
            self.assertEqual((await client.post(entry + "/preview", json=payload)).status_code, 409)
        async with self.backend() as (client, _):
            self.assertEqual((await client.get(route)).json(), [changed])

    async def test_ai_vacancy_draft_uses_only_verified_facts_and_marks_stale_versions(self):
        route = "/api/publication-drafts"
        data = {
            "title": "Монтажник", "country": "Польща", "city": "Краків",
            "description": "Синтетичний опис", "source": "urn:test:restricted-reference",
            "valid_until": "2099-01-01",
        }
        async with self.backend() as (client, _):
            vacancy = (await client.post("/api/vacancies", json=data)).json()
            vacancy_url = f"/api/vacancies/{vacancy['id']}"
            payload = {"vacancy_id": vacancy["id"]}
            with patch("ai_service._generate_text") as provider:
                self.assertEqual((await client.post(route, json=payload)).status_code, 409)
                provider.assert_not_called()
                self.assertEqual((await client.post(vacancy_url + "/verify")).status_code, 200)
                provider.return_value = '{"heading":"vacancy","sections":["description","location","valid_until"]}'
                response = await client.post(route, json=payload)
                self.assertEqual(response.status_code, 201)
                draft = response.json()
                self.assertTrue(draft["current"])
                self.assertEqual(
                    draft["text"], "Вакансія — Монтажник\n\nСинтетичний опис\n\nМісце роботи — Краків, Польща\n\nАктуальна до 2099-01-01",
                )
                self.assertNotIn(data["source"], repr(provider.call_args.kwargs["contents"]))
                provider.return_value = '{"heading":"vacancy","sections":["description","location","salary","valid_until"]}'
                rejected = await client.post(route, json=payload)
                self.assertEqual(rejected.status_code, 502)
                provider.return_value = '{"heading":"vacancy","sections":["description","description","valid_until"]}'
                self.assertEqual((await client.post(route, json=payload)).status_code, 502)
            self.assertEqual((await client.put(vacancy_url, json={**data, "description": "Оновлені умови"})).status_code, 200)
        async with self.backend() as (client, _):
            self.assertEqual((await client.get(route)).json(), [{**draft, "current": False}])

    async def test_ai_vacancy_draft_is_not_saved_if_verified_data_changes_during_generation(self):
        entered, release = threading.Event(), threading.Event()

        def generate(*args, **kwargs):
            entered.set()
            release.wait(5)
            return '{"heading":"title","sections":["location","description","valid_until"]}'

        async with self.backend() as (client, _):
            data = {"title": "Fixture", "country": "Poland", "description": "Fixture facts",
                    "source": "urn:test:race", "valid_until": "2099-01-01"}
            created = (await client.post("/api/vacancies", json=data)).json()
            vacancy = f"/api/vacancies/{created['id']}"
            self.assertEqual((await client.post(vacancy + "/verify")).status_code, 200)
            with patch("ai_service._generate_text", side_effect=generate):
                drafting = asyncio.create_task(client.post("/api/publication-drafts", json={"vacancy_id": created["id"]}))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                    self.assertEqual((await client.put(vacancy, json={**data, "description": "Changed facts"})).status_code, 200)
                finally:
                    release.set()
                self.assertEqual((await drafting).status_code, 409)
            self.assertEqual((await client.get("/api/publication-drafts")).json(), [])

    async def test_recruiting_source_policy_pairs_explicit_permission_rules_and_limits(self):
        route = "/api/publication-sources"
        chat_id = -1000000000042
        policy = {"rules": "Синтетичні правила джерела", "timezone": "Europe/Kyiv", "max_posts_per_day": 1}
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            telegram = self.dialog_client([self.synthetic_channel(), User(id=77, first_name="Fixture")])
            with patch("telegram_service.TelegramClient", return_value=telegram):
                self.assertEqual((await client.post("/api/accounts/1/chats/sync")).status_code, 200)
            self.assertEqual((await client.get(route)).json(), [])
            self.assertEqual((await client.put(route + "/77", json={**policy, "enabled": True})).status_code, 404)
            endpoint = f"{route}/{chat_id}"
            self.assertEqual((await client.put(endpoint, json={**policy, "max_posts_per_day": 3})).status_code, 422)
            self.assertEqual((await client.put(endpoint, json={**policy, "timezone": "Invalid/Zone"})).status_code, 422)
            saved = (await client.put(endpoint, json=policy)).json()
            self.assertFalse(saved["enabled"])
            approved = (await client.put(endpoint, json={**policy, "enabled": True})).json()
            self.assertTrue(approved["enabled"])
            self.assertEqual(approved["updated_at"], saved["updated_at"])
            catalog = (await client.get("/api/chats")).json()
            permission = next(chat["permissions"] for chat in catalog if chat["telegram_chat_id"] == chat_id)
            self.assertEqual(permission, {"monitoring": False, "ai_analysis": False, "recruiting_publication": True})
        async with self.backend() as (client, _):
            self.assertEqual((await client.get(route)).json(), [approved])
            revoked = await client.put(f"/api/chats/{chat_id}/permissions/recruiting_publication", json={"allowed": False})
            self.assertEqual(revoked.status_code, 200)
            self.assertEqual((await client.get(route)).json(), [{**approved, "enabled": False}])

    async def test_publication_calendar_reserves_quota_and_rejects_duplicate_or_expired_drafts(self):
        route = "/api/publication-plans"
        chat_id = -1000000000042
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            with patch("telegram_service.TelegramClient", return_value=self.dialog_client([self.synthetic_channel()])):
                self.assertEqual((await client.post("/api/accounts/1/chats/sync")).status_code, 200)
            policy = (await client.put(f"/api/publication-sources/{chat_id}", json={
                "rules": "Тестові правила", "timezone": "Europe/Kyiv", "max_posts_per_day": 1, "enabled": True,
            })).json()
            template = (await client.post("/api/publication-templates", json={"name": "Fixture", "body": "{title}"})).json()
            drafts = []
            for index in (1, 2):
                vacancy = (await client.post("/api/vacancies", json={
                    "title": f"Fixture {index}", "country": "Poland", "description": "Fixture",
                    "source": f"urn:test:plan-{index}", "valid_until": "2099-12-31",
                })).json()
                self.assertEqual((await client.post(f"/api/vacancies/{vacancy['id']}/verify")).status_code, 200)
                drafted = await client.post("/api/publication-drafts", json={"vacancy_id": vacancy["id"], "template_id": template["id"]})
                self.assertEqual(drafted.status_code, 201)
                drafts.append(drafted.json()["id"])

            common = {"chat_id": chat_id, "rules_reviewed_at": policy["updated_at"]}
            first_plan = {"draft_id": drafts[0], **common}
            expired = await client.post(route, json={**first_plan, "scheduled_at": "2100-01-02T00:00:00Z"})
            self.assertEqual(expired.status_code, 409)
            past = await client.post(route, json={**first_plan, "scheduled_at": "2000-01-02T00:00:00Z"})
            self.assertEqual(past.status_code, 422)
            stale_rules = await client.post(route, json={
                **first_plan, "scheduled_at": "2099-01-01T09:00:00+02:00", "rules_reviewed_at": "2000-01-01T00:00:00Z",
            })
            self.assertEqual(stale_rules.status_code, 409)
            results = await asyncio.gather(
                client.post(route, json={**first_plan, "scheduled_at": "2099-01-01T09:00:00+02:00"}),
                client.post(route, json={"draft_id": drafts[1], **common, "scheduled_at": "2099-01-01T11:00:00+02:00"}),
            )
            self.assertCountEqual([response.status_code for response in results], [201, 409])
            planned = next(response.json() for response in results if response.status_code == 201)
            self.assertTrue(planned["dry_run"])
            duplicate = await client.post(route, json={
                "draft_id": planned["draft_id"], **common, "scheduled_at": "2099-01-02T09:00:00+02:00",
            })
            self.assertEqual(duplicate.status_code, 409)
            cancelled = (await client.post(f"{route}/{planned['id']}/cancel")).json()
            self.assertEqual(cancelled["status"], "cancelled")

        async with self.backend() as (client, _):
            self.assertEqual((await client.get(route)).json(), [cancelled])

    async def test_publication_dispatch_simulates_by_default_and_uses_only_approved_recruiting_account(self):
        route = "/api/publication-plans"
        base = "/api/coordinator"
        chat_id = -1000000000042
        channel = self.synthetic_channel(admin_rights=ChatAdminRights(post_messages=True))
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            with patch("telegram_service.TelegramClient", return_value=self.dialog_client([channel])):
                self.assertEqual((await client.post("/api/accounts/2/chats/sync")).status_code, 200)
            policy_url = f"/api/publication-sources/{chat_id}"
            policy = (await client.put(policy_url, json={
                "rules": "Synthetic source rules", "timezone": "Europe/Kyiv", "max_posts_per_day": 2, "enabled": True,
            })).json()
            template = (await client.post("/api/publication-templates", json={"name": "Fixture", "body": "{title}"})).json()
            plans = []
            for index, mode in enumerate(({}, {"dry_run": False}, {"dry_run": False}), start=1):
                vacancy = (await client.post("/api/vacancies", json={
                    "title": f"Fixture {index}", "country": "Poland", "description": "Fixture",
                    "source": f"urn:test:dispatch-publication-{index}", "valid_until": "2099-12-31",
                })).json()
                self.assertEqual((await client.post(f"/api/vacancies/{vacancy['id']}/verify")).status_code, 200)
                draft = (await client.post("/api/publication-drafts", json={
                    "vacancy_id": vacancy["id"], "template_id": template["id"],
                })).json()
                planned = await client.post(route, json={
                    "draft_id": draft["id"], "chat_id": chat_id, "rules_reviewed_at": policy["updated_at"],
                    "scheduled_at": f"2099-01-{1 if index < 3 else 2:02d}T{8 + index:02d}:00:00Z", **mode,
                })
                self.assertEqual(planned.status_code, 201)
                plans.append(planned.json())
            async with self.sessions() as db:
                for index, plan in enumerate(plans, start=1):
                    record = await db.get(PublicationPlan, plan["id"])
                    record.scheduled_at = datetime(2000, 1, index)
                await db.commit()

            sender = self.dialog_client([])
            sender.get_entity = AsyncMock(return_value=channel)
            sender.send_message = AsyncMock(side_effect=[SimpleNamespace(id=55), TimeoutError("synthetic ambiguous result")])
            with patch("telegram_service.TelegramClient", return_value=sender) as factory:
                self.assertTrue((await client.post(base + "/start")).json()["running"])
                async with asyncio.timeout(12):
                    while True:
                        stats = (await client.get(base + "/stats")).json()
                        if stats["completed"] + stats["failed"] == 3:
                            break
                        await asyncio.sleep(0.08)
                self.assertFalse((await client.post(base + "/stop")).json()["running"])
                self.assertEqual(factory.call_count, 2)
                self.assertTrue(all(Path(call.args[0]).name == "000002" for call in factory.call_args_list))
                self.assertEqual([call.args[1] for call in sender.send_message.await_args_list], ["Fixture 2", "Fixture 3"])
                self.assertTrue(all(call.kwargs == {"parse_mode": None, "link_preview": False}
                                    for call in sender.send_message.await_args_list))
                self.assertEqual((stats["completed"], stats["failed"], stats["pending"]), (2, 1, 0))
            viewed = (await client.get(route)).json()
            self.assertEqual([(item["status"], item["account_id"], item["telegram_message_id"]) for item in viewed], [
                ("simulated", 2, None), ("published", 2, 55), ("review", 2, None),
            ])

    async def test_publication_sender_rechecks_consent_before_dispatching(self):
        channel = self.synthetic_channel(admin_rights=ChatAdminRights(post_messages=True))
        sender = self.dialog_client([])
        sender.get_entity = AsyncMock(return_value=channel)
        sender.send_message = AsyncMock()
        revoked = AsyncMock(return_value=False)
        with patch("telegram_service.TelegramClient", return_value=sender):
            with self.assertRaises(PublicationNotSent):
                await publish_recruiting_announcement("000002", -1000000000042, "Synthetic message", revoked)
        revoked.assert_awaited_once()
        sender.send_message.assert_not_awaited()
        sender.disconnect.assert_awaited_once()

    async def test_candidate_inquiry_requires_consent_permission_and_an_authentic_incoming_message(self):
        route = "/api/candidate-inquiries"
        user = User(id=77, first_name="Synthetic candidate")
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                account = await db.get(TelegramAccount, 2)
                account.role = None
                await db.commit()
            with patch("telegram_service.TelegramClient", return_value=self.dialog_client([user])):
                self.assertEqual((await client.post("/api/accounts/2/chats/sync")).status_code, 200)
            entry = {"account_id": 2, "telegram_user_id": 77, "telegram_message_id": 9}
            reader = self.dialog_client([])
            reader.get_entity = AsyncMock(return_value=user)
            reading = dict(id=9, sender_id=77, date=datetime(2026, 1, 2, tzinfo=timezone.utc),
                           message="Synthetic opt-in inquiry", fwd_from=None)
            reader.get_messages = AsyncMock(side_effect=[
                SimpleNamespace(**{**reading, "out": True}), SimpleNamespace(**{**reading, "out": False}),
            ])
            reader.send_message = AsyncMock()
            with patch("telegram_service.TelegramClient", return_value=reader) as factory:
                self.assertEqual((await client.post(route, json=entry)).status_code, 409)
                consent = {**entry, "consent_confirmed": True}
                self.assertEqual((await client.post(route, json=consent)).status_code, 409)
                factory.assert_not_called()
                self.assertEqual((await client.put("/api/candidate-inquiry-sources/77", json={"allowed": True})).status_code, 200)
                outgoing = await client.post(route, json=consent)
                self.assertEqual(outgoing.status_code, 409)
                accepted = await client.post(route, json=consent)
                self.assertEqual(accepted.status_code, 201)
                saved = accepted.json()
                self.assertEqual(saved["telegram_user_id"], 77)
                self.assertEqual(saved["received_at"], "2026-01-02T00:00:00Z")
                self.assertNotIn("Synthetic opt-in inquiry", accepted.text)
                self.assertEqual((await client.post(route, json=consent)).json(), saved)
                self.assertEqual(reader.get_messages.await_count, 2)
                reader.send_message.assert_not_awaited()
            async with self.sessions() as db:
                rows = (await db.scalars(select(CandidateInquiry))).all()
                self.assertEqual([row.text for row in rows], ["Synthetic opt-in inquiry"])
        async with self.backend() as (client, _):
            self.assertEqual((await client.get(route)).json(), [saved])

    async def test_candidate_retention_backfills_minimal_records_and_purges_inquiries(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.backend():
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                for user_id, confirmed in ((77, now - timedelta(days=120)), (78, now)):
                    db.add(TelegramChat(telegram_chat_id=user_id, title="Synthetic private chat", chat_type="private", observed_at=now))
                    db.add(TelegramSourcePermission(telegram_chat_id=user_id, operation="candidate_inquiry", allowed=True))
                    db.add(CandidateInquiry(
                        account_id=2, telegram_user_id=user_id, telegram_message_id=12, text="Synthetic private message",
                        received_at=confirmed, consent_confirmed_at=confirmed,
                    ))
                await db.commit()

        async with self.backend() as (client, _):
            listed = await client.get("/api/candidates")
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(listed.headers["Cache-Control"], "no-store")
            self.assertNotIn("Synthetic private message", listed.text)
            kept, = listed.json()
            self.assertEqual((kept["status"], kept["inquiry_count"]), ("new", 1))
            async with self.sessions() as db:
                candidates = (await db.scalars(select(Candidate.telegram_user_id))).all()
                self.assertEqual(candidates, [78])
                expired = await db.get(TelegramSourcePermission, (77, "candidate_inquiry"))
                self.assertFalse(expired.allowed)
            async with AsyncClient(
                transport=ASGITransport(app=main.app, client=("192.0.2.25", 1234)), base_url="http://test",
            ) as remote:
                self.assertEqual((await remote.get("/api/candidates")).status_code, 403)
                self.assertEqual((await remote.get("/api/candidate-inquiries")).status_code, 403)
            removed = await client.delete(f"/api/candidates/{kept['id']}")
            self.assertEqual(removed.status_code, 204)
            self.assertEqual((await client.get("/api/candidates")).json(), [])
            self.assertEqual((await client.get("/api/candidate-inquiries")).json(), [])
            async with self.sessions() as db:
                self.assertFalse((await db.get(TelegramSourcePermission, (78, "candidate_inquiry"))).allowed)

    async def test_candidate_inquiries_deduplicate_across_accounts_and_keep_distinct_messages(self):
        route = "/api/candidate-inquiries"
        received = datetime(2026, 5, 1, 12)
        user = User(id=77, first_name="Synthetic candidate")
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            self.assertEqual((await client.patch("/api/accounts/1/role", json={
                "role": "recruiting", "expected_role": "monitoring",
            })).status_code, 200)
            with patch("telegram_service.TelegramClient", side_effect=[self.dialog_client([user]), self.dialog_client([user])]):
                for account_id in (1, 2):
                    self.assertEqual((await client.post(f"/api/accounts/{account_id}/chats/sync")).status_code, 200)
            self.assertEqual((await client.put("/api/candidate-inquiry-sources/77", json={"allowed": True})).status_code, 200)
            first = {"account_id": 1, "telegram_message_id": 8, "telegram_user_id": 77, "consent_confirmed": True}
            second = {**first, "account_id": 2, "telegram_message_id": 36}
            sample = InboundInquiryMessage("Synthetic repeated inquiry", received)
            with patch("candidate_inquiries_api.read_inbound_inquiry", return_value=sample) as reader:
                left, right = await asyncio.gather(client.post(route, json=first), client.post(route, json=second))
                self.assertEqual((left.status_code, right.status_code), (201, 201))
                self.assertEqual(left.json()["id"], right.json()["id"])
                self.assertEqual((await client.post(route, json=second)).json()["id"], left.json()["id"])
                self.assertEqual(reader.await_count, 2)
                reader.return_value = InboundInquiryMessage(sample.text, received + timedelta(minutes=1))
                later = await client.post(route, json={**second, "telegram_message_id": 37})
                self.assertNotEqual(later.json()["id"], left.json()["id"])
            async with self.sessions() as db:
                receipts = (await db.scalars(select(CandidateInquiryReceipt))).all()
                self.assertEqual(len(receipts), 3)
        async with self.backend() as (client, _):
            candidates = (await client.get("/api/candidates")).json()
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0]["inquiry_count"], 2)
            self.assertEqual(len((await client.get(route)).json()), 2)

    async def test_emergency_stop_rejects_new_inquiries_and_discards_inflight_result(self):
        route = "/api/candidate-inquiries"
        reading = asyncio.Event()
        release = asyncio.Event()

        async def provider(_phone, _peer, _message_id):
            reading.set()
            await release.wait()
            return InboundInquiryMessage("Synthetic voluntary inquiry", datetime(2026, 5, 1, 12))

        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            user = User(id=77, first_name="Synthetic candidate")
            with patch("telegram_service.TelegramClient", return_value=self.dialog_client([user])):
                self.assertEqual((await client.post("/api/accounts/2/chats/sync")).status_code, 200)
            allowed = await client.put("/api/candidate-inquiry-sources/77", json={"allowed": True})
            self.assertEqual(allowed.status_code, 200)
            body = {"account_id": 2, "telegram_user_id": 77, "telegram_message_id": 1, "consent_confirmed": True}
            with patch("candidate_inquiries_api.read_inbound_inquiry", side_effect=provider) as telegram:
                accepted = asyncio.create_task(client.post(route, json=body))
                try:
                    await asyncio.wait_for(reading.wait(), 5)
                    stopped = await client.post("/api/coordinator/emergency-stop")
                    self.assertTrue(stopped.json()["automation"]["emergency_stopped"])
                    self.assertEqual((await client.post(route, json={**body, "telegram_message_id": 2})).status_code, 409)
                finally:
                    release.set()
                    finished = await asyncio.wait_for(accepted, 5)
                self.assertEqual(finished.status_code, 409)
                telegram.assert_awaited_once()
            self.assertEqual((await client.get(route)).json(), [])

    async def test_inquiry_analysis_checks_ai_consent_redacts_contacts_and_persists_relevance(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                candidate = Candidate(telegram_user_id=77, status="new", created_at=now, expires_at=now + timedelta(days=30))
                inquiry = CandidateInquiry(
                    account_id=2, telegram_user_id=77, telegram_message_id=1,
                    text="Шукаю роботу електрика у Польщі, +380 00 123 4567 x@example.test @fixture",
                    received_at=now, consent_confirmed_at=now,
                )
                db.add_all([
                    candidate, inquiry, TelegramChat(telegram_chat_id=77, title="Fixture", chat_type="private", observed_at=now),
                    TelegramSourcePermission(telegram_chat_id=77, operation="candidate_inquiry", allowed=True),
                ])
                await db.commit()
            vacancy = (await client.post("/api/vacancies", json={
                "title": "Електрик промисловий", "country": "Польща", "description": "Fixture",
                "source": "urn:test:analysis-match", "valid_until": "2099-01-01",
            })).json()
            self.assertEqual((await client.post(f"/api/vacancies/{vacancy['id']}/verify")).status_code, 200)
            route = f"/api/candidate-inquiries/{inquiry.id}/analysis"
            result = JobRequestClassification(is_job_seeker=True, occupation="Електрик", country="Польща",
                                              confidence=0.91, reason="Synthetic private reason")
            with patch("candidate_analysis_api.classify_job_request", return_value=result) as classify:
                self.assertEqual((await client.post(route, json={})).status_code, 409)
                self.assertEqual((await client.post(route, json={"consent_confirmed": True})).status_code, 409)
                classify.assert_not_called()
                permitted = await client.put("/api/chats/77/permissions/ai_analysis", json={"allowed": True})
                self.assertEqual(permitted.status_code, 200)
                response = await client.post(route, json={"consent_confirmed": True})
                self.assertEqual(response.status_code, 200)
                analysis = response.json()
                self.assertEqual((analysis["intends_employment"], analysis["relevant"], analysis["confidence"]), (True, True, 0.91))
                self.assertNotIn("Synthetic private reason", response.text)
                submitted = classify.call_args.args[0]
                self.assertNotIn("x@example.test", submitted)
                self.assertNotIn("+380", submitted)
                self.assertNotIn("@fixture", submitted)
                self.assertEqual((await client.post(route, json={"consent_confirmed": True})).json(), analysis)
                classify.assert_called_once()
        async with self.backend() as (client, _):
            self.assertEqual((await client.get(route)).json(), analysis)
            self.assertEqual((await client.delete(f"/api/candidates/{candidate.id}")).status_code, 204)
            async with self.sessions() as db:
                self.assertIsNone(await db.get(CandidateInquiryAnalysis, inquiry.id))

    async def test_candidate_matches_live_verified_vacancies_only(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                candidate = Candidate(telegram_user_id=77, status="new", created_at=now, expires_at=now + timedelta(days=30))
                inquiry = CandidateInquiry(account_id=2, telegram_user_id=77, telegram_message_id=1, text="Fixture",
                                           received_at=now, consent_confirmed_at=now)
                db.add_all([candidate, inquiry])
                await db.flush()
                db.add(CandidateInquiryAnalysis(inquiry_id=inquiry.id, occupation="електрик", country="ПОЛЬЩА",
                                               intends_employment=True, relevant=False, confidence=0.8, analyzed_at=now))
                await db.commit()
            fixture = {"title": "Електрик промисловий", "country": "Польща", "description": "Fixture",
                       "source": "urn:test:match", "valid_until": "2099-01-01"}
            cases = [
                {}, {"source": "urn:test:expired"}, {"source": "urn:test:draft"},
                {"source": "urn:test:other-country", "country": "Німеччина"},
                {"source": "urn:test:other-job", "title": "Кухар"},
            ]
            records = []
            for index, overrides in enumerate(cases):
                vacancy = (await client.post("/api/vacancies", json={**fixture, **overrides})).json()
                records.append(vacancy)
                if index != 2:
                    self.assertEqual((await client.post(f"/api/vacancies/{vacancy['id']}/verify")).status_code, 200)
            async with self.sessions() as db:
                expired = await db.get(Vacancy, records[1]["id"])
                expired.valid_until = datetime(2000, 1, 1).date()
                await db.commit()
            route = f"/api/candidates/{candidate.id}/matches"
            result = (await client.get(route)).json()
            self.assertEqual(result["inquiry_id"], inquiry.id)
            self.assertEqual([item["id"] for item in result["vacancies"]], [records[0]["id"]])
            await client.post(f"/api/vacancies/{records[0]['id']}/archive")
            self.assertEqual((await client.get(route)).json()["vacancies"], [])

    async def test_candidate_reply_drafts_use_verified_facts_and_never_dispatch(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                candidate = Candidate(telegram_user_id=77, status="new", created_at=now, expires_at=now + timedelta(days=10))
                inquiry = CandidateInquiry(account_id=2, telegram_user_id=77, telegram_message_id=1, text="Fixture",
                                           received_at=now, consent_confirmed_at=now)
                db.add_all([
                    candidate, inquiry, TelegramChat(telegram_chat_id=77, title="Fixture", chat_type="private", observed_at=now),
                    TelegramSourcePermission(telegram_chat_id=77, operation="candidate_inquiry", allowed=True),
                ])
                await db.commit()
            route = f"/api/candidates/{candidate.id}/reply-drafts"
            entry = {"inquiry_id": inquiry.id}
            with patch("telegram_service.TelegramClient") as telegram:
                clarification = (await client.post(route, json=entry)).json()
                self.assertEqual(clarification["kind"], "clarification")
                async with self.sessions() as db:
                    db.add(CandidateInquiryAnalysis(inquiry_id=inquiry.id, occupation="Електрик", country="Польща",
                                                   intends_employment=True, relevant=True, confidence=0.9, analyzed_at=now))
                    await db.commit()
                vacancy = (await client.post("/api/vacancies", json={
                    "title": "Електрик", "country": "Польща", "description": "Перевірений факт",
                    "source": "urn:test:reply", "valid_until": "2099-01-01",
                })).json()
                selection = {**entry, "vacancy_id": vacancy["id"]}
                self.assertEqual((await client.post(route, json=selection)).status_code, 409)
                vacancy_url = f"/api/vacancies/{vacancy['id']}"
                self.assertEqual((await client.post(vacancy_url + "/verify")).status_code, 200)
                saved = await client.post(route, json=selection)
                self.assertEqual(saved.status_code, 201)
                draft = saved.json()
                self.assertIn("рекрутинговий сервіс GramGPT", draft["text"])
                self.assertIn("Перевірений факт", draft["text"])
                self.assertNotIn("Зарплата", draft["text"])
                self.assertEqual((await client.post(route, json=entry)).status_code, 409)
                self.assertEqual((await client.post(vacancy_url + "/archive")).status_code, 200)
                self.assertFalse((await client.get(route)).json()[0]["current"])
                no_match = (await client.post(route, json=entry)).json()
                self.assertEqual(no_match["kind"], "no_match")
                telegram.assert_not_called()

    async def test_dialog_simulation_handoffs_opt_outs_and_deletion_without_sending(self):
        route = "/api/candidate-inquiries"
        user = User(id=77, first_name="Fixture")
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            with patch("telegram_service.TelegramClient", return_value=self.dialog_client([user])):
                self.assertEqual((await client.post("/api/accounts/2/chats/sync")).status_code, 200)
            self.assertEqual((await client.put("/api/candidate-inquiry-sources/77", json={"allowed": True})).status_code, 200)
            self.assertEqual((await client.put("/api/chats/77/permissions/ai_analysis", json={"allowed": True})).status_code, 200)
            payload = {"account_id": 2, "telegram_user_id": 77, "telegram_message_id": 1, "consent_confirmed": True}
            with patch("candidate_inquiries_api.read_inbound_inquiry", side_effect=[
                InboundInquiryMessage("Synthetic inquiry", datetime(2026, 1, 2)),
                InboundInquiryMessage("/stop", datetime(2026, 1, 3)),
            ]) as reader, patch("telegram_service.TelegramClient") as telegram:
                record = (await client.post(route, json=payload)).json()
                candidate, = (await client.get("/api/candidates")).json()
                root = f"/api/candidates/{candidate['id']}"
                dialog = root + "/dialog"
                self.assertEqual((await client.post(dialog, json={"action": "handoff"})).json()["status"], "human_review")
                reply = await client.post(root + "/reply-drafts", json={"inquiry_id": record["id"]})
                self.assertEqual(reply.status_code, 409)
                with patch("candidate_analysis_api.classify_job_request") as ai:
                    denied = await client.post(f"{route}/{record['id']}/analysis", json={"consent_confirmed": True})
                    self.assertEqual(denied.status_code, 409)
                    ai.assert_not_called()
                self.assertEqual((await client.post(dialog, json={"action": "review"})).json()["status"], "in_review")
                self.assertEqual((await client.post(route, json={**payload, "telegram_message_id": 2})).status_code, 201)
                stopped = (await client.get(dialog)).json()
                self.assertEqual(stopped["status"], "opted_out")
                self.assertEqual(stopped["events"][0]["origin"], "inbound")
                self.assertEqual((await client.post(route, json={**payload, "telegram_message_id": 3})).status_code, 409)
                self.assertEqual((await client.post(dialog, json={"action": "review"})).status_code, 409)
                deletion = (await client.post(dialog, json={"action": "request_deletion"})).json()
                self.assertEqual(deletion["status"], "deletion_requested")
                self.assertEqual((await client.delete(root)).status_code, 204)
                self.assertEqual(reader.await_count, 2)
                telegram.assert_not_called()
            async with self.sessions() as db:
                self.assertEqual((await db.scalars(select(CandidateDialogEvent))).all(), [])
                self.assertFalse((await db.get(TelegramSourcePermission, (77, "ai_analysis"))).allowed)
            self.assertEqual((await client.get(route)).json(), [])

    async def test_crm_filters_histories_and_exports_only_confirmed_selected_fields(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                selected = Candidate(telegram_user_id=77, status="in_review", created_at=now, expires_at=now + timedelta(days=7))
                withheld = Candidate(telegram_user_id=78, status="opted_out", created_at=now, expires_at=now + timedelta(days=7))
                inquiry = CandidateInquiry(account_id=2, telegram_user_id=77, telegram_message_id=1,
                                           text="Synthetic private content", received_at=now, consent_confirmed_at=now)
                db.add_all([selected, withheld, inquiry])
                await db.flush()
                db.add(CandidateInquiryAnalysis(
                    inquiry_id=inquiry.id, occupation="Електрик", country="Польща", intends_employment=True,
                    confidence=0.88, relevant=True, analyzed_at=now,
                ))
                await db.commit()
            response = await client.get("/api/candidates", params={"status": "in_review"})
            self.assertEqual([item["id"] for item in response.json()], [selected.id])
            history = f"/api/candidates/{selected.id}/history"
            self.assertIsNone((await client.get(history)).json()[0]["text"])
            details = (await client.get(history, params={"include_text": True})).json()[0]
            self.assertEqual(details["text"], "Synthetic private content")
            self.assertEqual(details["analysis"]["confidence"], 0.88)
            route = "/api/candidates/export"
            self.assertEqual((await client.post(route, json={"candidate_ids": [selected.id]})).status_code, 409)
            rejected = await client.post(route, json={"candidate_ids": [withheld.id], "confirm": True})
            self.assertEqual(rejected.status_code, 409)
            exported = await client.post(route, json={
                "candidate_ids": [selected.id], "confirm": True, "include_preferences": True,
            })
            self.assertEqual(exported.status_code, 200)
            self.assertEqual(exported.headers["Cache-Control"], "no-store")
            self.assertIn("attachment", exported.headers["Content-Disposition"])
            record, = exported.json()["candidates"]
            self.assertEqual(record["id"], selected.id)
            self.assertEqual(record["preferences"]["occupation"], "Електрик")
            self.assertNotIn("telegram_user_id", exported.text)
            self.assertNotIn("Synthetic private content", exported.text)

    async def test_dashboard_aggregates_local_records_in_the_requested_timezone(self):
        instant = datetime(2026, 11, 26, 22, 30, tzinfo=timezone.utc)
        now = instant.replace(tzinfo=None)
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                db.add(TelegramAccountAvailability(account_id=1, state="available", checked_at=now, last_success_at=now))
                db.add(Candidate(telegram_user_id=77, status="new", created_at=now, expires_at=now + timedelta(days=30)))
                db.add(CandidateInquiry(account_id=2, telegram_user_id=77, telegram_message_id=1,
                                        text="Fixture", received_at=now, consent_confirmed_at=now))
                for index, status in enumerate(("published", "simulated", "planned"), start=1):
                    db.add(PublicationPlan(
                        id=index, draft_id=index, vacancy_id=index, chat_id=-10042,
                        policy_updated_at=now, scheduled_at=now, reviewed_at=now,
                        status=status, dry_run=status != "published", finished_at=None if status == "planned" else now,
                    ))
                db.add(CoordinatorTaskActivity(
                    task_id=8, attempt=1, task_type="monitoring", account_id=1,
                    status="completed", occurred_at=now, duration_ms=100,
                ))
                await db.commit()
            with patch("analytics_stats.datetime", wraps=datetime) as clock:
                clock.now.return_value = instant
                response = await client.get("/api/dashboard", params={"timezone": "Europe/Kyiv"})
            self.assertEqual(response.status_code, 200)
            stats = response.json()
            self.assertEqual((stats["accounts"], stats["active_campaigns"], stats["messages_sent"], stats["leads"],
                              stats["available_accounts"]), (5, 1, 1, 1, 1))
            self.assertEqual(len(stats["activity"]), 7)
            self.assertEqual(stats["activity"][-1], {"day": "2026-11-27", "messages": 1, "leads": 1})
            self.assertEqual(stats["activity"][-2]["messages"], 0)
            self.assertEqual(stats["recent_activity"][0]["task_type"], "monitoring")
            self.assertEqual((await client.get("/api/dashboard", params={"timezone": "Invalid/Zone"})).status_code, 422)

    async def test_account_analytics_reports_actual_tasks_errors_duration_and_availability(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                db.add(TelegramAccountAvailability(account_id=1, state="available", checked_at=now, last_success_at=now))
                for task_id, status in ((1, "completed"), (2, "running"), (3, "pending")):
                    db.add(CoordinatorTask(id=task_id, task_type="sync", status=status, priority=0, account_id=1, created_at=now))
                for attempt, error, millis in ((1, "timeout", 1000), (2, "interrupted", 9000), (3, None, 500)):
                    db.add(CoordinatorTaskActivity(task_id=1, attempt=attempt, task_type="sync", account_id=1,
                                                  status="retry" if error else "completed", error_category=error,
                                                  occurred_at=now, duration_ms=millis))
                await db.commit()
            response = await client.get("/api/analytics/accounts")
            self.assertEqual(response.status_code, 200)
            by_id = {row["account_id"]: row for row in response.json()}
            row = by_id[1]
            self.assertEqual((row["completed"], row["running"], row["pending"], row["errors"], row["duration_ms"]),
                             (1, 1, 1, 2, 1500))
            self.assertEqual(row["availability"], "available")
            self.assertEqual(by_id[2]["availability"], "unknown")
            self.assertEqual(by_id[2]["duration_ms"], 0)

    async def test_source_analytics_counts_allowed_posts_relevance_and_private_inbound_evidence(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                db.add_all([
                    TelegramChat(telegram_chat_id=chat_id, title=f"Fixture {chat_id}", chat_type=kind, observed_at=now)
                    for chat_id, kind in ((-10042, "channel"), (-10043, "group"), (77, "private"), (78, "private"))
                ])
                db.add(TelegramSourcePermission(telegram_chat_id=-10042, operation="monitoring", allowed=True))
                db.add_all([
                    MonitoredPost(channel_id=index, post_id=9, text="Fixture", telegram_chat_id=chat_id)
                    for index, chat_id in enumerate((-10042, -10042, -10043), start=1)
                ])
                db.add(Candidate(telegram_user_id=77, status="new", created_at=now, expires_at=now + timedelta(days=10)))
                inquiry = CandidateInquiry(account_id=2, telegram_user_id=77, telegram_message_id=1, text="Fixture",
                                            received_at=now, consent_confirmed_at=now)
                db.add(inquiry)
                db.add(CoordinatorTask(id=4, task_type="monitoring", status="failed", priority=0,
                                       chat_id=-10042, account_id=1, created_at=now))
                await db.flush()
                db.add(CandidateInquiryAnalysis(inquiry_id=inquiry.id, intends_employment=True,
                                                 relevant=True, confidence=0.8, analyzed_at=now))
                db.add(CoordinatorTaskActivity(task_id=4, attempt=1, task_type="monitoring", account_id=1,
                                               status="failed", error_category="timeout", occurred_at=now, duration_ms=500))
                await db.commit()
            response = await client.get("/api/analytics/sources")
            self.assertEqual(response.status_code, 200)
            rows = {item["chat_id"]: item for item in response.json()}
            self.assertNotIn(78, rows)
            self.assertEqual((rows[-10042]["allowed_messages"], rows[-10042]["errors"]), (1, 1))
            self.assertEqual(rows[-10043]["allowed_messages"], 0)
            self.assertEqual((rows[77]["voluntary_responses"], rows[77]["relevant_inquiries"]), (1, 1))

    async def test_gemini_analytics_meters_provider_usage_cache_errors_and_estimates(self):
        tokens = SimpleNamespace(prompt_token_count=1000, cached_content_token_count=200,
                                 candidates_token_count=100, thoughts_token_count=50)
        async with self.backend() as (client, _):
            with patch.object(ai_service.client.models, "generate_content", side_effect=[
                SimpleNamespace(text="Synthetic draft", usage_metadata=tokens), TimeoutError("synthetic timeout"),
            ]):
                self.assertEqual(await asyncio.to_thread(ai_service.generate_comment, "Synthetic input"), "Synthetic draft")
                with self.assertRaises(GeminiError):
                    await asyncio.to_thread(ai_service.generate_comment, "Synthetic input")
            async with self.sessions() as db:
                await classify_and_store(db, -100, 1, "Synthetic cache fixture")
                await classify_and_store(db, -100, 1, "Synthetic cache fixture")
            record_gemini_usage(ai_service.MODEL, retries=1)
            response = await client.get("/api/analytics/gemini")
            self.assertEqual(response.status_code, 200)
            saved, = response.json()
            self.assertEqual((saved["requests"], saved["cache_hits"], saved["errors"], saved["retries"], saved["metered_requests"]),
                             (2, 1, 1, 1, 1))
            self.assertEqual((saved["input_tokens"], saved["cached_input_tokens"], saved["output_tokens"]), (800, 200, 150))
            self.assertAlmostEqual(saved["estimated_standard_usd"], 0.000621)
            self.assertIn("gemini-3.5-flash-lite", saved["pricing_source"])
        async with self.backend() as (client, _):
            self.assertEqual((await client.get("/api/analytics/gemini")).json(), [saved])

    async def test_reports_use_local_calendar_periods_and_export_actual_inquiry_conversion(self):
        now = datetime(2026, 11, 26, 12)
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async with self.sessions() as db:
                candidate = Candidate(telegram_user_id=77, status="new", created_at=now, expires_at=datetime(2099, 1, 1))
                rows = [
                    CandidateInquiry(account_id=2, telegram_user_id=77, telegram_message_id=index,
                                     text="Synthetic private text", received_at=received, consent_confirmed_at=now)
                    for index, received in enumerate((
                        datetime(2026, 11, 25, 22, 1), datetime(2026, 11, 26, 12), datetime(2026, 11, 26, 22, 1),
                    ), start=1)
                ]
                db.add_all([candidate, *rows])
                await db.flush()
                db.add(CandidateReplyDraft(candidate_id=candidate.id, inquiry_id=rows[0].id,
                                           kind="clarification", text="Synthetic reply", created_at=now))
                await db.commit()
            route = "/api/analytics/reports"
            scope = {"date": "2026-11-26", "timezone": "Europe/Kyiv"}
            day = (await client.get(route, params={**scope, "period": "day"})).json()
            self.assertEqual((day["inquiries"], day["with_reply"], day["conversion_percent"]), (2, 1, 50))
            week = (await client.get(route, params={**scope, "period": "week"})).json()
            self.assertEqual((week["start_date"], week["end_date"], week["inquiries"]), ("2026-11-23", "2026-11-29", 3))
            month = (await client.get(route, params={**scope, "period": "month"})).json()
            self.assertEqual((month["start_date"], month["end_date"], month["inquiries"]), ("2026-11-01", "2026-11-30", 3))
            exported = await client.get(route, params={**scope, "period": "week", "format": "csv"})
            self.assertEqual(exported.status_code, 200)
            self.assertIn("attachment", exported.headers["Content-Disposition"])
            self.assertIn("Конверсія", exported.content.decode("utf-8-sig"))
            self.assertNotIn("Synthetic private text", exported.text)

    async def test_shutdown_drains_active_job(self):
        entered = threading.Event()
        release = threading.Event()

        def classify(*args, **kwargs):
            entered.set()
            release.wait(5)
            return self.result

        self.classify.side_effect = classify
        async with self.backend() as (client, queue):
            await queue.enqueue(-100, 1, "synthetic active job")
            await self.request(client, "POST", "/start")
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            await self.wait_for(client, "/counts", "processing", 1)
            # Release the classifier only once the lifespan has entered stop().
            stop = queue.stop

            async def release_on_stop():
                release.set()
                await stop()

            queue.stop = release_on_stop

        self.assertFalse(queue.running)
        async with self.backend() as (client, _):
            self.assertEqual((await self.request(client, "GET", "/counts"))["completed"], 1)

    async def prepare_monitor(self):
        self.enterContext(patch("monitor_service.AsyncSessionLocal", self.sessions))
        fetch = self.enterContext(patch("monitor_service.get_channel_posts", new_callable=AsyncMock))
        async with self.sessions() as db:
            db.add_all([
                TelegramAccount(id=1, name="Synthetic", phone="000123", status="connected", role="monitoring"),
                TelegramChannel(id=1, username="fixture", telegram_chat_id=-100),
                TelegramChat(telegram_chat_id=-100, title="Fixture source", username="fixture", chat_type="supergroup",
                             observed_at=datetime(2026, 1, 1)),
                TelegramAccountChat(account_id=1, telegram_chat_id=-100, active=True,
                                    rights={"can_read": True}, last_seen_at=datetime(2026, 1, 1)),
                TelegramSourcePermission(telegram_chat_id=-100, operation="monitoring", allowed=True),
                TelegramSourcePermission(telegram_chat_id=-100, operation="ai_analysis", allowed=True),
            ])
            await db.commit()
        self.enterContext(patch.multiple(main.channel_monitor, account_id=1, channel_ids=[1]))
        return fetch

    async def test_neuro_prompt_and_local_draft_survive_restart_and_preserve_operator_edit(self):
        settings = {"analysis_instruction": "Synthetic classification instruction", "draft_enabled": True,
                    "draft_text": "Synthetic local reply", "draft_use_gemini": False}
        async with self.backend() as (client, _):
            fetch = await self.prepare_monitor()
            self.assertFalse((await self.request(client, "GET", "/neuro-settings"))["draft_enabled"])
            await self.request(client, "PUT", "/neuro-settings", json=settings)
            await self.request(client, "PUT", "/auto-analysis", json={"enabled": True, "allowed_chat_ids": [-100]})
            fetch.return_value = [{"chat_id": -100, "id": 2, "text": "Synthetic job seeker"}]
            await main.channel_monitor.check_channels()
            await self.request(client, "POST", "/start")
            await self.wait_for(client, "/counts", "completed", 1)
            self.assertEqual(self.classify.call_args.kwargs["analysis_instruction"], settings["analysis_instruction"])
            saved = (await client.get("/api/monitor/posts")).json()[0]
            self.assertEqual(saved["comment_draft"], {"text": settings["draft_text"], "status": "draft"})
            response = await client.post("/api/comment-drafts", json={
                "channel": "fixture", "post_id": 2, "text": "Operator edit",
            })
            self.assertEqual(response.status_code, 200)
        async with self.backend() as (client, _):
            self.assertEqual(await self.request(client, "GET", "/neuro-settings"), settings)
            self.assertFalse((await self.request(client, "GET", "/status"))["running"])
            fetch.return_value = [{"chat_id": -100, "id": 2, "text": "Edited source message"}]
            await main.channel_monitor.check_channels()
            await self.request(client, "POST", "/start")
            await self.wait_for(client, "/counts", "completed", 2)
            async with self.sessions() as db:
                drafts = (await db.scalars(select(CommentDraft))).all()
                self.assertEqual([(draft.text, draft.status) for draft in drafts], [("Operator edit", "draft")])

    async def test_legacy_monitor_checks_permissions_before_provider_and_ai_queue(self):
        async with self.backend() as (client, _):
            fetch = await self.prepare_monitor()
            hours = "/api/coordinator/role-work-hours/monitoring"
            self.assertEqual((await client.put(hours, json={"timezone": "UTC", "windows": []})).status_code, 200)
            await main.channel_monitor.check_channels()
            fetch.assert_not_awaited()
            self.assertEqual((await client.delete(hours)).status_code, 204)
            await self.request(client, "PUT", "/auto-analysis", json={"enabled": True, "allowed_chat_ids": [-100]})
            for operation in ("ai_analysis", "monitoring"):
                response = await client.put(f"/api/chats/-100/permissions/{operation}", json={"allowed": False})
                self.assertEqual(response.status_code, 200)
                if operation == "ai_analysis":
                    fetch.return_value = [{"chat_id": -100, "id": 1, "text": "Synthetic message"}]
                    await main.channel_monitor.check_channels()
                    fetch.assert_awaited_once()
                    self.assertEqual((await self.request(client, "GET", "/counts"))["pending"], 0)
                else:
                    fetch.reset_mock()
                    start = await client.post("/api/monitor/start", json={"account_id": 1, "channel_ids": [1]})
                    self.assertEqual(start.status_code, 409)
                    await main.channel_monitor.check_channels()
                    fetch.assert_not_awaited()

    async def test_neuro_gemini_drafts_are_local_and_recheck_consent_before_saving(self):
        entered = threading.Event()
        release = threading.Event()
        settings = {"draft_enabled": True, "draft_use_gemini": True, "draft_text": "Synthetic instruction"}

        def generate(post_text, **_options):
            if post_text == "Second inquiry":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("Synthetic generator was not released")
            return "Synthetic Gemini reply"

        with patch("classification_queue.generate_comment", side_effect=generate) as generator:
            async with self.backend() as (client, _):
                fetch = await self.prepare_monitor()
                await self.request(client, "PUT", "/neuro-settings", json=settings)
                await self.request(client, "PUT", "/auto-analysis", json={"enabled": True, "allowed_chat_ids": [-100]})
                fetch.return_value = [{"chat_id": -100, "id": 1, "text": "First inquiry"}]
                await main.channel_monitor.check_channels()
                await self.request(client, "POST", "/start")
                await self.wait_for(client, "/counts", "completed", 1)
                draft = (await client.get("/api/monitor/posts")).json()[0]["comment_draft"]
                self.assertEqual(draft, {"text": "Synthetic Gemini reply", "status": "draft"})
                self.assertIn(settings["draft_text"], generator.call_args.kwargs["custom_prompt"])

            async with self.backend() as (client, _):
                self.assertTrue((await self.request(client, "GET", "/neuro-settings"))["draft_use_gemini"])
                fetch.return_value = [{"chat_id": -100, "id": 2, "text": "Second inquiry"}]
                await main.channel_monitor.check_channels()
                await self.request(client, "POST", "/start")
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                    revoked = await client.put("/api/chats/-100/permissions/ai_analysis", json={"allowed": False})
                    self.assertEqual(revoked.status_code, 200)
                finally:
                    release.set()
                await self.wait_for(client, "/counts", "completed", 2)
                async with self.sessions() as db:
                    self.assertEqual(len((await db.scalars(select(CommentDraft))).all()), 1)

    async def test_neuro_draft_rechecks_source_opt_in_after_classification(self):
        entered = threading.Event()
        release = threading.Event()

        def classifier(*_args, **_kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Synthetic classifier was not released")
            return self.result

        self.classify.side_effect = classifier
        async with self.backend() as (client, _):
            fetch = await self.prepare_monitor()
            await self.request(client, "PUT", "/neuro-settings", json={"draft_enabled": True})
            await self.request(client, "PUT", "/auto-analysis", json={"enabled": True, "allowed_chat_ids": [-100]})
            fetch.return_value = [{"chat_id": -100, "id": 3, "text": "Synthetic inquiry"}]
            await main.channel_monitor.check_channels()
            await self.request(client, "POST", "/start")
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                await self.request(client, "PUT", "/auto-analysis", json={"enabled": True, "allowed_chat_ids": []})
            finally:
                release.set()
            async with asyncio.timeout(5):
                while True:
                    async with self.sessions() as db:
                        state = await db.scalar(select(ClassificationJob.status))
                        self.assertIsNone(await db.scalar(select(CommentDraft.id)))
                    if state == "completed":
                        break
                    await asyncio.sleep(.01)

    async def test_monitor_opt_in_allowlist_edits_and_persistence(self):
        settings = {"enabled": True, "allowed_chat_ids": [-100]}
        async with self.backend() as (client, _):
            fetch = await self.prepare_monitor()
            self.assertEqual(await self.request(client, "GET", "/auto-analysis"), {
                "enabled": False, "allowed_chat_ids": [],
            })
            fetch.return_value = [{"chat_id": -100, "id": 1, "text": "Seen before opt-in"}]
            await main.channel_monitor.check_channels()
            await self.request(client, "PUT", "/auto-analysis", json=settings)
            fetch.return_value += [
                {"chat_id": -100, "id": 2, "text": "First version"},
                {"chat_id": -101, "id": 3, "text": "Disallowed source"},
                {"id": 4, "text": "Missing source"},
                {"chat_id": -100, "id": 5, "text": "  "},
                {"chat_id": -100, "id": 6, "text": None},
            ]
            await main.channel_monitor.check_channels()
            await main.channel_monitor.check_channels()
            self.assertTrue(fetch.call_args.kwargs["include_chat_id"])
            self.assertEqual((await self.request(client, "GET", "/counts"))["pending"], 1)
            self.classify.assert_not_called()

        async with self.backend() as (client, _):
            self.assertEqual(await self.request(client, "GET", "/auto-analysis"), settings)
            fetch.return_value = [{"chat_id": -100, "id": 2, "text": "Second version", "edit_date": "v2"}]
            await main.channel_monitor.check_channels()
            await main.channel_monitor.check_channels()
            fetch.return_value[0].update(text="First version", edit_date="v3")
            await main.channel_monitor.check_channels()
            await self.request(client, "POST", "/start")
            await self.wait_for(client, "/counts", "completed", 3)
            self.assertEqual([call.args[0] for call in self.classify.call_args_list], [
                "First version", "Second version", "First version",
            ])
            async with self.sessions() as db:
                rows = (await db.execute(select(ClassificationJob.chat_id, ClassificationJob.message_id))).all()
                self.assertEqual(rows, [(-100, 2)] * 3)
                post = await db.scalar(select(MonitoredPost).where(MonitoredPost.post_id == 2))
                self.assertEqual(post.text, "First version")
            await self.request(client, "PUT", "/auto-analysis", json=dict(settings, enabled=False))
            fetch.return_value.append({"chat_id": -100, "id": 7, "text": "New while disabled"})
            await main.channel_monitor.check_channels()
            self.assertEqual(await self.request(client, "GET", "/counts"), {
                "pending": 0, "processing": 0, "completed": 3, "failed": 0,
            })

        async with self.backend() as (client, _):
            self.assertFalse((await self.request(client, "GET", "/auto-analysis"))["enabled"])

    async def test_monitor_scans_while_classifier_is_waiting_and_after_quota_pause(self):
        entered = threading.Event()
        release = threading.Event()

        def quota_error(*args, **kwargs):
            entered.set()
            release.wait(5)
            raise GeminiError("rate_limit", 429, "Synthetic error")

        self.classify.side_effect = quota_error
        async with self.backend() as (client, _):
            fetch = await self.prepare_monitor()
            await self.request(client, "PUT", "/auto-analysis", json={
                "enabled": True, "allowed_chat_ids": [-100],
            })
            fetch.return_value = [{"chat_id": -100, "id": 1, "text": "Synthetic first"}]
            await main.channel_monitor.check_channels()
            await self.request(client, "POST", "/start")
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                fetch.return_value = [{"chat_id": -100, "id": 2, "text": "Synthetic second"}]
                await asyncio.wait_for(main.channel_monitor.check_channels(), 1)
                self.assertFalse(release.is_set())
            finally:
                release.set()
            await self.wait_for(client, "/status", "paused", True)
            fetch.return_value = [{"chat_id": -100, "id": 3, "text": "Synthetic third"}]
            await asyncio.wait_for(main.channel_monitor.check_channels(), 1)
            self.assertEqual((await self.request(client, "GET", "/counts"))["pending"], 3)
            self.classify.side_effect = None
            await self.request(client, "POST", "/resume")
            await self.wait_for(client, "/counts", "completed", 3)

    async def test_monitor_retries_failed_write_without_logging_payload(self):
        async with self.backend() as (client, queue):
            fetch = await self.prepare_monitor()
            await self.request(client, "PUT", "/auto-analysis", json={
                "enabled": True, "allowed_chat_ids": [-100],
            })
            fetch.return_value = [{"chat_id": -100, "id": 1, "text": "Private fixture"}]
            with patch.object(queue, "enqueue", side_effect=ValueError("Private error")):
                with self.assertLogs("monitor_service", level="WARNING") as logs:
                    await main.channel_monitor.check_channels()
            self.assertNotIn("Private", "\n".join(logs.output))
            async with self.sessions() as db:
                self.assertIsNone(await db.scalar(select(MonitoredPost)))
            self.assertEqual((await self.request(client, "GET", "/counts"))["pending"], 0)
            await main.channel_monitor.check_channels()
            self.assertEqual((await self.request(client, "GET", "/counts"))["pending"], 1)

    async def test_monitored_post_results_match_telegram_identity_and_current_text(self):
        async with self.backend() as (client, queue):
            fetch = await self.prepare_monitor()
            fetch.return_value = [{"chat_id": -100, "id": 7, "text": "Synthetic text"}]
            await main.channel_monitor.check_channels()
            channels = await client.get("/api/channels")
            self.assertEqual(channels.status_code, 200)
            self.assertEqual((channels.json()[0]["id"], channels.json()[0]["telegram_chat_id"]), (1, -100))

            async def classification():
                response = await client.get("/api/monitor/posts")
                self.assertEqual(response.status_code, 200)
                return response.json()[0]["classification"]

            await queue.enqueue(-100, 7, "Synthetic text")
            await self.request(client, "POST", "/start")
            await self.wait_for(client, "/counts", "completed", 1)
            self.assertEqual(await classification(), self.result.model_dump())

            fetch.return_value[0].update(text="Changed synthetic text")
            await main.channel_monitor.check_channels()
            self.assertIsNone(await classification())

            fetch.return_value[0].update(text="Synthetic text", chat_id=-101)
            await main.channel_monitor.check_channels()
            self.assertIsNone(await classification())

    async def test_account_roles_bulk_conflicts_and_persistence(self):
        async with self.backend() as (client, _):
            ids = []
            for index in range(2):
                response = await client.post("/api/accounts", json={
                    "name": f"Synthetic {index}", "phone": f"00000{index}",
                })
                self.assertEqual(response.status_code, 200)
                account = response.json()
                self.assertIsNone(account["role"])
                self.assertTrue(account["enabled"])
                ids.append(account["id"])

            route = "/api/accounts/roles"
            first = f"/api/accounts/{ids[0]}"
            bulk = {"account_ids": ids, "role": "monitoring", "expected_role": None}
            response = await client.patch(route, json=bulk)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([account["role"] for account in response.json()], ["monitoring"] * 2)
            for invalid_ids, status in (([ids[0], ids[0]], 422), ([ids[0], 999], 404)):
                response = await client.patch(route, json={"account_ids": invalid_ids, "role": None})
                self.assertEqual(response.status_code, status)
                self.assertEqual((await client.get(first + "/role")).json()["role"], "monitoring")

            responses = await asyncio.gather(*(
                client.patch(first + "/role", json={"role": role, "expected_role": "monitoring"})
                for role in ("recruiting", None)
            ))
            self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
            result = await client.patch(first + "/role", json={"role": "recruiting"})
            self.assertEqual(result.json()["role"], "recruiting")
            conflict = await client.patch(route, json=dict(bulk, role=None, expected_role="monitoring"))
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual((await client.get(route)).json()[1]["role"], "monitoring")
            removed = await client.patch(f"/api/accounts/{ids[1]}/role", json={"role": None})
            self.assertIsNone(removed.json()["role"])
            invalid_role = await client.patch(first + "/role", json={"role": "both"})
            self.assertEqual(invalid_role.status_code, 422)
            disabled = await client.patch(first + "/enabled", json={"enabled": False})
            self.assertEqual(disabled.status_code, 200)

        async with self.backend() as (client, _):
            result = await client.get(first + "/role")
            self.assertEqual(result.json(), {"id": ids[0], "role": "recruiting", "enabled": False})
            enabled = await client.patch(first + "/enabled", json={"enabled": True})
            self.assertEqual(enabled.json(), {"id": ids[0], "role": "recruiting", "enabled": True})

    async def test_explicit_account_assignments_respect_enabled_without_fixed_role(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(directory) / "coordinator.db"
        self.enterContext(patch.object(main.account_coordinator, "db_path", path))
        main.account_coordinator.init_db()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO coordinator_groups(username, created_at) VALUES ('fixture', '2026-01-01')")
        async with self.backend() as (client, _):
            fetch = await self.prepare_monitor()
            fetch.return_value = []
            await main.channel_monitor.check_channels()
            fetch.assert_awaited_once()
            fetch.reset_mock()
            group = "/api/coordinator/groups/1/assign"
            assignment = {"account_id": 1}
            self.assertEqual((await client.patch(group, json=assignment)).status_code, 200)
            self.assertEqual((await client.patch("/api/accounts/1/role", json={"role": None})).status_code, 200)
            start = await client.post("/api/monitor/start", json={"account_id": 1, "channel_ids": [1]})
            self.assertEqual(start.status_code, 200)
            await client.patch("/api/accounts/1/role", json={"role": "monitoring"})
            await client.patch("/api/accounts/1/enabled", json={"enabled": False})
            await main.channel_monitor.check_channels()
            fetch.assert_not_awaited()
            with patch.object(main, "send_login_code", new_callable=AsyncMock) as login:
                self.assertEqual((await client.post("/api/accounts/1/connect")).status_code, 409)
                login.assert_not_awaited()
            with patch.object(main, "check_telegram_account", new_callable=AsyncMock) as check:
                response = await client.post("/api/telegram/check-account", json={"phone": "+000-123"})
                self.assertEqual(response.status_code, 409)
                check.assert_not_awaited()
            self.assertEqual((await client.patch(group, json={"account_id": None})).status_code, 200)

    async def test_account_migration_preserves_legacy_rows(self):
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE telegram_accounts (id INTEGER PRIMARY KEY, name VARCHAR(100) NOT NULL, "
                "phone VARCHAR(30) NOT NULL UNIQUE, status VARCHAR(30) NOT NULL, created_at DATETIME NOT NULL)"
            )
            await connection.exec_driver_sql(
                "INSERT INTO telegram_accounts VALUES (7, 'Legacy fixture', '000007', 'connected', '2026-01-01')"
            )
            await connection.exec_driver_sql(
                "CREATE TABLE coordinator_tasks (id INTEGER PRIMARY KEY, task_type TEXT, status TEXT, "
                "priority INTEGER, created_at DATETIME, started_at DATETIME, finished_at DATETIME)"
            )
            await connection.exec_driver_sql(
                "INSERT INTO coordinator_tasks VALUES (9, 'sync', 'pending', 3, '2026-01-01', NULL, NULL)"
            )
        backup_path = self.db_path.with_name("before-migration.db")
        with closing(sqlite3.connect(self.db_path)) as source, closing(sqlite3.connect(backup_path)) as backup:
            source.backup(backup)
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(backup.execute("SELECT name FROM telegram_accounts").fetchone(), ("Legacy fixture",))
        with patch.object(database, "engine", self.engine), patch.object(main, "init_db", database.init_db):
            for attempt in range(2):
                async with self.backend() as (client, _):
                    response = await client.get("/api/accounts")
                    self.assertEqual(response.status_code, 200)
                    account = response.json()[0]
                    self.assertEqual((account["id"], account["status"], account["role"], account["enabled"]),
                                     (7, "connected", None, True))
                    snapshot = await client.get("/api/accounts/7/chats")
                    self.assertEqual(snapshot.status_code, 200)
                    self.assertEqual(snapshot.json(), {"account_id": 7, "last_synced_at": None, "chats": []})
                    async with self.sessions() as db:
                        task = await db.get(CoordinatorTask, 9)
                        self.assertEqual((task.status, task.priority, task.chat_id, task.account_id),
                                         ("pending", 3, None, None))
                        if attempt == 0:
                            db.add(TelegramAccountAvailability(account_id=7, state="unauthorized",
                                                                checked_at=datetime(2026, 1, 2)))
                            await db.commit()
                    history = (await client.get("/api/account-dashboard/7")).json()["status_history"]
                    self.assertEqual([(event["state"], event["source"]) for event in history],
                                     [("unauthorized", "telegram_check")])

    async def test_neuro_migration_preserves_template_and_backs_up_before_adding_gemini_option(self):
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE neuro_automation_settings (id INTEGER PRIMARY KEY, "
                "analysis_instruction VARCHAR NOT NULL, draft_enabled BOOLEAN NOT NULL, draft_text VARCHAR NOT NULL)"
            )
            await connection.exec_driver_sql(
                "INSERT INTO neuro_automation_settings VALUES (1, 'Legacy prompt', 1, 'Legacy draft')"
            )
        with patch.object(database, "engine", self.engine), patch.object(main, "init_db", database.init_db):
            async with self.backend() as (client, _):
                settings = await self.request(client, "GET", "/neuro-settings")
                self.assertEqual(settings, {
                    "analysis_instruction": "Legacy prompt", "draft_enabled": True,
                    "draft_text": "Legacy draft", "draft_use_gemini": False,
                })
        backups = list((self.db_path.parent / "backups").glob("*.db"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(backup.execute("SELECT * FROM neuro_automation_settings").fetchone(),
                             (1, "Legacy prompt", 1, "Legacy draft"))

    def dialog_client(self, entities, *, failure=None, authorized=True):
        async def dialogs(**options):
            self.assertTrue(options["ignore_migrated"])
            for entity in entities:
                yield SimpleNamespace(entity=entity)
            if failure is not None:
                raise failure

        return SimpleNamespace(
            connect=AsyncMock(), disconnect=AsyncMock(), is_user_authorized=AsyncMock(return_value=authorized),
            iter_dialogs=dialogs,
        )

    def synthetic_channel(self, title="Synthetic channel", **options):
        return Channel(id=42, title=title, photo=ChatPhotoEmpty(), date=None, broadcast=True, **options)

    async def seed_chat_accounts(self):
        async with self.sessions() as db:
            db.add_all([
                TelegramAccount(id=1, name="Monitor", phone="000001", status="connected", role="monitoring"),
                TelegramAccount(id=2, name="Recruiter", phone="000002", status="connected", role="recruiting"),
                TelegramAccount(id=3, name="Unassigned", phone="000003", status="connected"),
                TelegramAccount(id=4, name="Disabled", phone="000004", status="connected", role="monitoring", enabled=False),
                TelegramAccount(id=5, name="Disconnected", phone="000005", role="recruiting"),
            ])
            await db.commit()

    async def test_chat_sync_deduplicates_and_refreshes_account_access(self):
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            first = "/api/accounts/1/chats"
            second = "/api/accounts/2/chats"
            self.assertIsNone((await client.get(first)).json()["last_synced_at"])
            self.assertEqual((await client.get("/api/chats")).json(), [])
            channel = self.synthetic_channel(username="initial")
            group = Channel(
                id=43, title="Restricted group", photo=ChatPhotoEmpty(), date=None, megagroup=True,
                banned_rights=ChatBannedRights(until_date=None, send_plain=True),
            )
            private = User(id=42, first_name="Synthetic contact")
            basic_group = Chat(id=42, title="Synthetic group", photo=ChatPhotoEmpty(),
                               participants_count=2, date=None, version=1)
            monitor = self.dialog_client([
                channel, channel, group, private, basic_group,
                self.synthetic_channel(left=True), User(id=2, is_self=True),
            ])
            recruiter = self.dialog_client([self.synthetic_channel(
                "Renamed channel", username="renamed", admin_rights=ChatAdminRights(post_messages=True),
            )])
            refreshed = self.dialog_client([group])
            with patch("telegram_service.TelegramClient", side_effect=[monitor, recruiter, refreshed]):
                initial = await client.post(first + "/sync")
                self.assertEqual(initial.status_code, 200)
                by_type = {chat["chat_type"]: chat for chat in initial.json()["chats"]}
                self.assertEqual(len(initial.json()["chats"]), 4)
                self.assertFalse(by_type["channel"]["rights"]["can_post"])
                self.assertFalse(by_type["supergroup"]["rights"]["can_send_text"])
                self.assertEqual(by_type["channel"]["telegram_chat_id"], -1000000000042)
                self.assertIsNone(by_type["private"]["rights"]["can_send_text"])
                self.assertEqual(by_type["group"]["telegram_chat_id"], -42)

                other = await client.post(second + "/sync")
                self.assertEqual(other.status_code, 200)
                self.assertTrue(other.json()["chats"][0]["rights"]["can_post"])
                update = await client.post(first + "/sync")
                self.assertEqual(update.status_code, 200)
                self.assertGreater(update.json()["last_synced_at"], initial.json()["last_synced_at"])
                inactive = next(chat for chat in update.json()["chats"] if chat["chat_type"] == "channel")
                self.assertFalse(inactive["active"])
                self.assertIsNone(inactive["rights"])
                self.assertEqual(inactive["username"], "renamed")
                self.assertTrue((await client.get(second)).json()["chats"][0]["active"])
            for telegram in (monitor, recruiter, refreshed):
                telegram.disconnect.assert_awaited_once()
            async with self.sessions() as db:
                self.assertEqual(len((await db.scalars(select(TelegramChat))).all()), 4)
            catalog_response = await client.get("/api/chats")
            self.assertEqual(catalog_response.status_code, 200)
            catalog = catalog_response.json()
            self.assertEqual(len(catalog), 4)
            channel_entry = next(chat for chat in catalog if chat["chat_type"] == "channel")
            self.assertEqual(channel_entry["title"], "Renamed channel")
            monitor_access, recruiter_access = channel_entry["accounts"]
            self.assertEqual((monitor_access["account_id"], monitor_access["active"], monitor_access["rights"]),
                             (1, False, None))
            self.assertEqual(monitor_access["last_synced_at"], update.json()["last_synced_at"])
            self.assertEqual((recruiter_access["account_id"], recruiter_access["role"], recruiter_access["available"]),
                             (2, "recruiting", True))
            self.assertEqual(recruiter_access["last_synced_at"], other.json()["last_synced_at"])
            self.assertTrue(recruiter_access["rights"]["can_post"])

            async def recruiter_matrix_entry():
                entries = (await client.get("/api/chats")).json()
                return next(chat for chat in entries if chat["chat_type"] == "channel")["accounts"][1]

            self.assertEqual((await client.patch("/api/accounts/2/enabled", json={"enabled": False})).status_code, 200)
            disabled = await recruiter_matrix_entry()
            self.assertTrue(disabled["active"])
            self.assertFalse(disabled["enabled"])
            self.assertFalse(disabled["available"])
            self.assertEqual((await client.patch("/api/accounts/2/enabled", json={"enabled": True})).status_code, 200)
            role_route = "/api/accounts/2/role"
            self.assertEqual((await client.patch(role_route, json={"role": None, "expected_role": "recruiting"})).status_code, 200)
            self.assertTrue((await recruiter_matrix_entry())["available"])
            self.assertEqual((await client.patch(role_route, json={"role": "recruiting", "expected_role": None})).status_code, 200)
            self.assertEqual(await recruiter_matrix_entry(), recruiter_access)
            self.assertEqual((await client.get("/api/channels")).json(), [])
            self.assertEqual((await self.request(client, "GET", "/auto-analysis"))["allowed_chat_ids"], [])

        async with self.backend() as (client, _):
            self.assertEqual((await client.get(first)).json(), update.json())
            self.assertEqual((await client.get("/api/chats")).json(), catalog)

    async def test_account_availability_preserves_last_success_and_stops_monitor(self):
        route = "/api/accounts/1/check"
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            with patch.object(main, "check_telegram_account", new_callable=AsyncMock) as check:
                self.assertEqual((await client.post("/api/accounts/4/check")).status_code, 409)
                check.assert_not_awaited()
                check.side_effect = [
                    {"connected": True}, TimeoutError("Synthetic timeout"),
                    {"connected": False}, {"connected": True},
                ]
                available = (await client.post(route)).json()
                self.assertEqual(available["state"], "available")
                self.assertIsNotNone(available["last_success_at"])
                with (
                    patch.object(main.channel_monitor, "account_id", 1),
                    patch.object(main.channel_monitor, "stop", new_callable=AsyncMock) as stop,
                ):
                    unavailable = (await client.post(route)).json()
                    self.assertEqual(unavailable["state"], "network_error")
                    self.assertEqual(unavailable["last_success_at"], available["last_success_at"])
                    stop.assert_awaited_once()
                denied = await client.post("/api/monitor/start", json={"account_id": 1, "channel_ids": [1]})
                self.assertEqual(denied.status_code, 409)
                unauthorized = (await client.post(route)).json()
                self.assertEqual(unauthorized["state"], "unauthorized")
                self.assertEqual(unauthorized["last_success_at"], available["last_success_at"])
                restored = (await client.post(route)).json()
                self.assertEqual(restored["state"], "available")
                self.assertGreater(restored["last_success_at"], available["last_success_at"])
                self.assertEqual(check.await_count, 4)

        async with self.backend() as (client, _):
            accounts = (await client.get("/api/accounts")).json()
            saved = next(account for account in accounts if account["id"] == 1)["availability"]
            self.assertEqual(saved["state"], restored["state"])
            for key in ("checked_at", "last_success_at"):
                self.assertEqual(datetime.fromisoformat(saved[key]), datetime.fromisoformat(restored[key]))
            self.assertEqual(next(account for account in accounts if account["id"] == 2)["availability"]["state"], "unknown")

    async def assert_multi_account_catalog(self, total):
        accounts = [
            TelegramAccount(
                id=index, name=f"Account {index:03d}", phone=f"{index:06d}", status="connected",
                role="recruiting" if index % 2 == 0 else "monitoring",
            )
            for index in range(1, total + 1)
        ]
        async with self.backend() as (client, _):
            async with self.sessions() as db:
                db.add_all(accounts)
                await db.commit()

            def make_client(session_path, *_args, **_kwargs):
                account_id = int(Path(session_path).name)
                rights = ChatAdminRights(post_messages=True) if account_id % 2 == 0 else None
                channel = self.synthetic_channel(admin_rights=rights)
                return self.dialog_client([channel, channel])

            with patch("telegram_service.TelegramClient", side_effect=make_client) as factory:
                for start in range(1, total + 1, 5):
                    responses = await asyncio.gather(*[
                        client.post(f"/api/accounts/{index}/chats/sync")
                        for index in range(start, min(start + 5, total + 1))
                    ])
                    for response in responses:
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(len(response.json()["chats"]), 1)
                self.assertEqual(factory.call_count, total)

            catalog = (await client.get("/api/chats")).json()
            self.assertEqual(len(catalog), 1)
            chat = catalog[0]
            self.assertEqual(len(chat["accounts"]), total)
            for access in chat["accounts"]:
                recruiting = access["account_id"] % 2 == 0
                self.assertEqual(access["role"], "recruiting" if recruiting else "monitoring")
                self.assertTrue(access["available"])
                self.assertEqual(access["rights"]["can_post"], recruiting)

            with patch("telegram_service.TelegramClient", return_value=self.dialog_client([])):
                refreshed = await client.post("/api/accounts/1/chats/sync")
                self.assertEqual(refreshed.status_code, 200)
            self.assertEqual((await client.patch("/api/accounts/2/enabled", json={"enabled": False})).status_code, 200)
            permission = f"/api/chats/{chat['telegram_chat_id']}/permissions/monitoring"
            self.assertEqual((await client.put(permission, json={"allowed": True})).status_code, 200)

        async with self.backend() as (client, _):
            catalog = (await client.get("/api/chats")).json()
            self.assertEqual(len(catalog), 1)
            chat = catalog[0]
            self.assertEqual(len(chat["accounts"]), total)
            self.assertFalse(chat["accounts"][0]["active"])
            self.assertIsNone(chat["accounts"][0]["rights"])
            self.assertFalse(chat["accounts"][1]["enabled"])
            self.assertFalse(chat["accounts"][1]["available"])
            self.assertEqual(chat["accounts"][1]["role"], "recruiting")
            self.assertTrue(chat["accounts"][-1]["available"])
            self.assertTrue(chat["permissions"]["monitoring"])
            self.assertFalse(chat["permissions"]["ai_analysis"])
            saved_accounts = (await client.get("/api/accounts")).json()
            self.assertEqual(len(saved_accounts), total)

    async def test_catalog_with_5_accounts(self):
        await self.assert_multi_account_catalog(5)

    async def test_catalog_with_20_accounts(self):
        await self.assert_multi_account_catalog(20)

    async def test_catalog_with_50_accounts(self):
        await self.assert_multi_account_catalog(50)

    async def test_source_permissions_default_off_and_persist_independently(self):
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            telegram = self.dialog_client([self.synthetic_channel()])
            with patch("telegram_service.TelegramClient", return_value=telegram):
                self.assertEqual((await client.post("/api/accounts/1/chats/sync")).status_code, 200)

            async def permissions():
                response = await client.get("/api/chats")
                self.assertEqual(response.status_code, 200)
                return response.json()[0]["permissions"]

            self.assertEqual(await permissions(), {
                "monitoring": False, "ai_analysis": False, "recruiting_publication": False,
            })
            route = "/api/chats/-1000000000042/permissions"
            with patch("telegram_service.TelegramClient") as factory:
                monitor, analysis = await asyncio.gather(
                    client.put(route + "/monitoring", json={"allowed": True}),
                    client.put(route + "/ai_analysis", json={"allowed": True}),
                )
                self.assertEqual((monitor.status_code, analysis.status_code), (200, 200))
                self.assertEqual((await client.put(route + "/monitoring", json={"allowed": False})).status_code, 200)
                self.assertEqual((await client.put(route + "/unknown", json={"allowed": True})).status_code, 422)
                self.assertEqual((await client.put("/api/chats/99/permissions/monitoring",
                                                   json={"allowed": True})).status_code, 404)
                self.assertEqual((await client.put(route + "/recruiting_publication",
                                                   json={"allowed": True})).status_code, 200)
                factory.assert_not_called()
            expected = {"monitoring": False, "ai_analysis": True, "recruiting_publication": True}
            self.assertEqual(await permissions(), expected)
            self.assertFalse((await self.request(client, "GET", "/auto-analysis"))["enabled"])

        async with self.backend() as (client, _):
            self.assertEqual(await permissions(), expected)

    async def test_source_import_normalizes_and_deduplicates_without_telegram(self):
        route = "/api/chat-sources"
        with patch("telegram_service.TelegramClient") as telegram:
            async with self.backend() as (client, _):
                entries = [
                    " @Example_Source ", "https://T.ME/example_source/", "telegram.me/OTHER_SOURCE",
                    "-001234", "-1234", "0", "9223372036854775808",
                    "https://not-t.me/example_source", "t.me/+invite",
                ]
                response = await client.post(route + "/import", json={"entries": entries})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"added": 3, "duplicates": 2, "invalid_rows": [6, 7, 8, 9]})
                repeated = await client.post(route + "/import", json={"entries": entries})
                self.assertEqual(repeated.json(), {"added": 0, "duplicates": 5, "invalid_rows": [6, 7, 8, 9]})
                self.assertEqual((await client.get("/api/chats")).json(), [])
                self.assertEqual((await client.get("/api/channels")).json(), [])
            async with self.backend() as (client, _):
                self.assertEqual((await client.get(route)).json(), ["-1234", "@example_source", "@other_source"])
            telegram.assert_not_called()

    async def test_chat_sync_rejects_ineligible_accounts_and_keeps_snapshot_on_failure(self):
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            with patch("telegram_service.TelegramClient") as factory:
                for account_id, expected in ((4, 409), (5, 409), (6, 404)):
                    response = await client.post(f"/api/accounts/{account_id}/chats/sync")
                    self.assertEqual(response.status_code, expected)
                factory.assert_not_called()
            roleless = self.dialog_client([])
            with patch("telegram_service.TelegramClient", return_value=roleless):
                response = await client.post("/api/accounts/3/chats/sync")
                self.assertEqual(response.status_code, 200)
                roleless.disconnect.assert_awaited_once()
            route = "/api/accounts/1/chats"
            original = self.dialog_client([])
            quota = self.dialog_client(
                [self.synthetic_channel()], failure=FloodWaitError(request=None, capture=17),
            )
            broken = self.dialog_client([self.synthetic_channel()], failure=OSError("Private fixture"))
            unauthorized = self.dialog_client([], authorized=False)
            timed_out = self.dialog_client([], failure=TimeoutError("Private timeout"))
            with (
                patch("telegram_service.TelegramClient", side_effect=[original, quota, broken, unauthorized, timed_out]) as factory,
                patch("telegram_service.monotonic", return_value=100) as clock,
            ):
                empty = await client.post(route + "/sync")
                self.assertEqual(empty.status_code, 200)
                self.assertEqual(empty.json()["chats"], [])
                self.assertIsNotNone(empty.json()["last_synced_at"])
                throttled = await client.post(route + "/sync")
                self.assertEqual((throttled.status_code, throttled.headers["Retry-After"]), (429, "17"))
                clock.return_value = 108
                blocked = await client.post(route + "/sync")
                self.assertEqual((blocked.status_code, blocked.headers["Retry-After"]), (429, "9"))
                self.assertEqual(factory.call_count, 2)
                clock.return_value = 117
                failed = await client.post(route + "/sync")
                self.assertEqual(failed.status_code, 502)
                self.assertNotIn("Private fixture", failed.text)
                self.assertEqual((await client.post(route + "/sync")).status_code, 409)
                timeout = await client.post(route + "/sync")
                self.assertEqual(timeout.status_code, 504)
                self.assertNotIn("Private timeout", timeout.text)
            self.assertEqual((await client.get(route)).json(), empty.json())
            for telegram in (original, quota, broken, unauthorized, timed_out):
                telegram.disconnect.assert_awaited_once()

    async def test_chat_sync_cannot_overwrite_newer_snapshot(self):
        started = asyncio.Event()
        release = asyncio.Event()
        async with self.backend() as (client, _):
            await self.seed_chat_accounts()
            async def hold():
                started.set()
                await release.wait()

            requests = 0

            async def snapshots(_phone):
                nonlocal requests
                requests += 1
                if requests == 1:
                    await hold()
                    return [account_dialog(self.synthetic_channel("Older title"))]
                return [account_dialog(self.synthetic_channel("Newer title"))]

            route = "/api/accounts/1/chats/sync"
            with patch("chat_sync_service.list_account_dialogs", side_effect=snapshots):
                older_request = asyncio.create_task(client.post(route))
                try:
                    await asyncio.wait_for(started.wait(), 5)
                    self.assertEqual((await client.post(route)).status_code, 200)
                finally:
                    release.set()
                self.assertEqual((await older_request).status_code, 409)
            response = await client.get("/api/accounts/1/chats")
            self.assertEqual(response.json()["chats"][0]["title"], "Newer title")

            started.clear()
            release.clear()
            disabled_during_fetch = self.dialog_client([self.synthetic_channel("Discarded title")])
            disabled_during_fetch.connect.side_effect = hold
            with patch("telegram_service.TelegramClient", return_value=disabled_during_fetch):
                pending = asyncio.create_task(client.post(route))
                try:
                    await asyncio.wait_for(started.wait(), 5)
                    disabled = await client.patch("/api/accounts/1/enabled", json={"enabled": False})
                    self.assertEqual(disabled.status_code, 200)
                finally:
                    release.set()
                self.assertEqual((await pending).status_code, 409)
            self.assertEqual((await client.get("/api/accounts/1/chats")).json(), response.json())

    async def test_telegram_read_gate_serializes_each_session_and_bounds_parallel_reads(self):
        ready = asyncio.Event()
        release = asyncio.Event()
        in_use = set()
        peak = 0

        @guarded_telegram_read
        async def read(phone):
            nonlocal peak
            key = phone.removeprefix("+")
            self.assertNotIn(key, in_use)
            in_use.add(key)
            peak = max(peak, len(in_use))
            if len(in_use) == 8:
                ready.set()
            try:
                await release.wait()
            finally:
                in_use.remove(key)

        pending = asyncio.gather(*(read(str(i)) for i in range(9)), read("+0"))
        try:
            await asyncio.wait_for(ready.wait(), timeout=3)
            self.assertFalse(pending.done())
        finally:
            release.set()
            await pending
        self.assertEqual(peak, 8)

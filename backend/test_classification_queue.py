import asyncio
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch("dotenv.load_dotenv"), patch("google.genai.Client"):
    from ai_service import GeminiError, JobRequestClassification
    from classification_queue import ClassificationQueue

from database import Base
from models import ClassificationJob, MessageClassification


class ClassificationQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        db_path = (Path(directory) / "queue.db").as_posix()
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
            await db.run_sync(Base.metadata.create_all)
        self.result = JobRequestClassification(
            is_job_seeker=True, occupation=None, country=None,
            confidence=0.9, reason="Explicit request",
        )
        self.classify = self.enterContext(
            patch("classification_service.classify_job_request", return_value=self.result)
        )

    def queue(self, allowed=(-100,), **options):
        queue = ClassificationQueue(
            allowed, sessions=self.sessions, poll_interval=0.01,
            retry_delay=0, **options,
        )
        self.addAsyncCleanup(queue.stop)
        return queue

    async def read_job(self, job_id):
        async with self.sessions() as db:
            return await db.get(ClassificationJob, job_id)

    async def wait_for_status(self, job_id, status):
        async with asyncio.timeout(5):
            while True:
                job = await self.read_job(job_id)
                if job.status == status:
                    return job
                await asyncio.sleep(0.01)

    async def test_allowed_source_deduplication_and_completion(self):
        queue = self.queue()
        with self.assertRaises(PermissionError):
            await queue.enqueue(-101, 1, "Job search")
        job_id, duplicate = await asyncio.gather(
            queue.enqueue(-100, 1, "Job search"),
            queue.enqueue(-100, 1, "Job search"),
        )
        self.assertEqual(job_id, duplicate)
        self.assertEqual((await self.read_job(job_id)).status, "pending")
        self.classify.assert_not_called()
        await queue.start()
        await queue.start()
        completed = await self.wait_for_status(job_id, "completed")
        self.assertEqual(completed.attempts, 1)
        self.assertEqual(await queue.enqueue(-100, 1, "Job search"), job_id)
        self.classify.assert_called_once_with("Job search", timeout_ms=30000)
        async with self.sessions() as db:
            self.assertIsNotNone(await db.get(MessageClassification, (-100, 1)))

    async def test_concurrency_is_bounded_and_stop_can_restart(self):
        queue = self.queue(concurrency=2)
        release = threading.Event()
        lock = threading.Lock()
        active = peak = 0

        def blocking_classifier(*args, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            release.wait(5)
            with lock:
                active -= 1
            return self.result

        self.classify.side_effect = blocking_classifier
        jobs = [await queue.enqueue(-100, i, "Job search") for i in range(1, 5)]
        await queue.start()
        try:
            async with asyncio.timeout(5):
                while peak < 2:
                    await asyncio.sleep(0.01)
            self.assertEqual((await self.read_job(jobs[2])).status, "pending")
            stopping = asyncio.create_task(queue.stop())
            await asyncio.sleep(0)
        finally:
            release.set()
        await stopping
        self.assertEqual(peak, 2)
        self.assertEqual((await self.read_job(jobs[2])).status, "pending")
        await queue.start()
        for job_id in jobs:
            await self.wait_for_status(job_id, "completed")

    async def test_timeout_does_not_save_late_result_and_retries_are_bounded(self):
        queue = self.queue(timeout=0.01, max_attempts=2)

        def late_result(*args, **kwargs):
            time.sleep(0.06)
            return self.result

        self.classify.side_effect = late_result
        job_id = await queue.enqueue(-100, 1, "Job search")
        await queue.start()
        failed = await self.wait_for_status(job_id, "failed")
        self.assertEqual((failed.attempts, failed.last_error), (2, "timeout"))
        self.assertEqual(self.classify.call_count, 2)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(MessageClassification, (-100, 1)))

    async def test_permanent_error_is_not_retried(self):
        queue = self.queue()
        self.classify.side_effect = GeminiError("authorization", 502, "Unauthorized")
        job_id = await queue.enqueue(-100, 1, "Job search")
        await queue.start()
        failed = await self.wait_for_status(job_id, "failed")
        self.assertEqual((failed.attempts, failed.last_error), (1, "authorization"))

    async def test_quota_pauses_queue_across_restart_until_resume(self):
        queue = self.queue(concurrency=1)
        self.classify.side_effect = GeminiError("rate_limit", 429, "Quota")
        first = await queue.enqueue(-100, 1, "First")
        second = await queue.enqueue(-100, 2, "Second")
        await queue.start()
        async with asyncio.timeout(5):
            while not queue.paused:
                await asyncio.sleep(0.01)
        await queue.stop()
        job = await self.read_job(first)
        self.assertEqual((job.status, job.attempts, job.last_error), ("pending", 0, "rate_limit"))

        restarted = self.queue(concurrency=1)
        await restarted.start()
        self.assertTrue(restarted.paused)
        self.assertEqual((await self.read_job(second)).status, "pending")
        self.classify.assert_called_once()
        self.classify.side_effect = None
        await restarted.resume()
        await self.wait_for_status(first, "completed")
        await self.wait_for_status(second, "completed")
        self.assertEqual(self.classify.call_count, 3)

    async def test_recovers_processing_and_preserves_revision_order(self):
        queue = self.queue()
        first = await queue.enqueue(-100, 1, "Original")
        edited = await queue.enqueue(-100, 1, "Edited")
        async with self.sessions() as db:
            await db.execute(update(ClassificationJob).where(
                ClassificationJob.id == first
            ).values(status="processing", attempts=1))
            await db.commit()
        self.classify.side_effect = [
            GeminiError("unavailable", 503, "Unavailable"), self.result, self.result,
        ]
        await queue.start()
        await self.wait_for_status(edited, "completed")
        self.assertEqual((await self.read_job(first)).attempts, 2)
        self.assertEqual(
            [call.args[0] for call in self.classify.call_args_list],
            ["Original", "Original", "Edited"],
        )

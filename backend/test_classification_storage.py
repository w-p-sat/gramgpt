import asyncio
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch("dotenv.load_dotenv"), patch("google.genai.Client"):
    from ai_service import GeminiError, JobRequestClassification
    from classification_service import classify_and_store

from database import Base
from models import MessageClassification


class ClassificationStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        database_path = (Path(directory) / "test.db").as_posix()
        engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.result = JobRequestClassification(
            is_job_seeker=True, occupation=None, country="Польща",
            confidence=0.9, reason="Автор прямо шукає роботу.",
        )
        self.classify = self.enterContext(
            patch("classification_service.classify_job_request", return_value=self.result)
        )

        # Simulate an existing installation with data before the new table is added.
        async with engine.begin() as connection:
            await connection.execute(text(
                "CREATE TABLE telegram_channels "
                "(id INTEGER PRIMARY KEY, username VARCHAR NOT NULL UNIQUE, "
                "created_at DATETIME NOT NULL)"
            ))
            await connection.execute(text(
                "INSERT INTO telegram_channels VALUES (1, 'existing', CURRENT_TIMESTAMP)"
            ))
            await connection.run_sync(Base.metadata.create_all)
            await connection.run_sync(Base.metadata.create_all)

    async def analyze(self, post_text, chat_id=-1001234567890, message_id=7):
        async with self.sessions() as db:
            return await classify_and_store(db, chat_id, message_id, post_text)

    async def test_saves_result_and_reuses_it_on_a_new_session(self):
        message = "Шукаю роботу в Польщі"
        self.assertEqual(await self.analyze(message), self.result)
        self.assertEqual(await self.analyze(message), self.result)
        self.classify.assert_called_once_with(message)

        async with self.sessions() as db:
            row = await db.get(MessageClassification, (-1001234567890, 7))
            self.assertEqual(row.text_hash, sha256(message.encode("utf-8")).hexdigest())
            self.assertIsNotNone(row.analyzed_at)
            self.assertEqual((row.chat_id, row.message_id), (-1001234567890, 7))
            self.assertEqual(
                JobRequestClassification.model_validate(row, from_attributes=True),
                self.result,
            )
            self.assertEqual(
                await db.scalar(text("SELECT username FROM telegram_channels WHERE id = 1")),
                "existing",
            )

    async def test_edit_replaces_result_and_timestamp_without_duplicate(self):
        await self.analyze("Шукаю роботу")
        async with self.sessions() as db:
            first = await db.get(MessageClassification, (-1001234567890, 7))

        updated = self.result.model_copy(update={"country": "Україна"})
        self.classify.return_value = updated
        edited = "Шукаю роботу в Україні"
        self.assertEqual(await self.analyze(edited), updated)
        self.assertEqual(await self.analyze(edited), updated)
        self.assertEqual(self.classify.call_count, 2)

        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(MessageClassification)), 1)
            row = await db.get(MessageClassification, (-1001234567890, 7))
            self.assertEqual(row.text_hash, sha256(edited.encode("utf-8")).hexdigest())
            self.assertEqual(row.country, "Україна")
            self.assertGreater(row.analyzed_at, first.analyzed_at)

    async def test_messages_in_different_chats_are_independent(self):
        await self.analyze("Шукаю роботу", chat_id=-101)
        await self.analyze("Шукаю роботу", chat_id=-102)
        self.assertEqual(self.classify.call_count, 2)

    async def test_concurrent_requests_for_same_text_classify_once(self):
        results = await asyncio.gather(
            self.analyze("Шукаю роботу"),
            self.analyze("Шукаю роботу"),
        )
        self.assertEqual(results, [self.result, self.result])
        self.classify.assert_called_once()

    async def test_failed_reanalysis_leaves_previous_result_and_can_be_retried(self):
        original = "Шукаю роботу"
        edited = "Шукаю роботу в Україні"
        await self.analyze(original)
        self.classify.side_effect = GeminiError("timeout", 504, "Тайм-аут")
        with self.assertRaises(GeminiError):
            await self.analyze(edited)
        self.assertEqual(await self.analyze(original), self.result)
        self.assertEqual(self.classify.call_count, 2)

        self.classify.side_effect = None
        self.assertEqual(await self.analyze(edited), self.result)
        self.assertEqual(self.classify.call_count, 3)

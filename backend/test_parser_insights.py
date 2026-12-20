"""Офлайн-тести аналітики, самодіагностики та адаптивного словника Parser V3 (без звернень до Telegram)."""
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import models  # noqa: F401  registers tables
import parser_insights
from database import Base
from group_discovery_models import (
    AUTOMATIC_PRESET, NATIVE_CONTINUOUS, SEARCH_BOT, CatalogLedger, GroupSearchPreset, GroupSearchRun, NativeSearchHistory,
)
from models import AutomationControl, CoordinatorTask, CoordinatorTaskActivity
from parser_geography import infer_country, mentioned_countries
from parser_native_plan import canonical, learned_terms, plan_phrases
from parser_targets import terms

NOW = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)


class FakeCoordinator:
    def __init__(self, running=False, fails=False):
        self.dispatch_running = running
        self.fails = fails
        self.starts = 0

    async def start_background_worker(self, name):
        self.starts += 1
        if self.fails:
            raise RuntimeError("lease held")
        self.dispatch_running = True


class InsightsDatabase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.directory.name) / 'insights.db'}")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as db:
            db.add(AutomationControl(id=1, enabled=True, emergency_stopped=False))
            db.add(GroupSearchPreset(id=4, name="Тест", options={"queries": ["українці"], "target": {
                "keywords": ["українці"], "countries": ["Польща"], "telegram_search": "contacts"}}))
            await db.commit()
        self.items = []

        async def inventory(preset_id, db, view, q):
            return list(self.items), {}

        parser_insights.register_inventory(inventory)
        parser_insights._state.update(checked_at=None, health=[], synced={}, first_synced={}, heals=[])

    async def asyncTearDown(self):
        parser_insights.register_inventory(None)
        await self.engine.dispose()
        self.directory.cleanup()

    def item(self, number, found):
        return {"key": f"id:{number}", "username": f"group{number}", "first_seen_at": found.isoformat(),
                "checked_at": found.isoformat()}


class LedgerTests(InsightsDatabase):
    async def test_first_sync_keeps_history_dates_and_later_groups_count_as_growth(self):
        self.items = [self.item(1, NOW - timedelta(days=3)), self.item(2, NOW - timedelta(minutes=5))]
        async with self.sessions() as db:
            self.assertEqual(await parser_insights.sync_ledger(db, 4, NOW), 2)
            self.items.append(self.item(3, NOW - timedelta(days=10)))  # found long ago, confirmed now
            self.assertEqual(await parser_insights.sync_ledger(db, 4, NOW + timedelta(minutes=1)), 1)
            self.assertEqual(await parser_insights.sync_ledger(db, 4, NOW + timedelta(minutes=2)), 0)
            stats = await parser_insights.growth(db, 4, NOW + timedelta(minutes=3), NOW - timedelta(hours=1))
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["m15"], 2)  # group 2 (found 5 min ago) and group 3 (entered now)
        self.assertEqual(stats["h24"], 2)
        self.assertEqual(stats["period"], 2)
        self.assertIsNotNone(stats["last_entered_at"])

    async def test_ledger_has_no_duplicates_for_the_same_group(self):
        self.items = [self.item(1, NOW), self.item(1, NOW)]
        async with self.sessions() as db:
            await parser_insights.sync_ledger(db, 4, NOW)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CatalogLedger)), 1)


class DiagnosisTests(InsightsDatabase):
    async def test_stopped_coordinator_is_restarted_a_bounded_number_of_times(self):
        coordinator = FakeCoordinator(fails=True)

        async def wanted():
            return True

        for _ in range(5):
            async with self.sessions() as db:
                checks = await parser_insights.diagnose(db, coordinator, wanted, heal=True, instant=NOW)
        self.assertEqual(coordinator.starts, parser_insights.HEAL_LIMIT["coordinator"])
        self.assertEqual(checks[-1]["code"], "coordinator_down")

    async def test_coordinator_stopped_by_user_is_left_stopped(self):
        coordinator = FakeCoordinator()

        async def unwanted():
            return False

        async with self.sessions() as db:
            checks = await parser_insights.diagnose(db, coordinator, unwanted, heal=True, instant=NOW)
        self.assertEqual(coordinator.starts, 0)
        self.assertNotIn("coordinator_down", [item["code"] for item in checks])

    async def test_orphaned_running_task_returns_to_queue(self):
        naive = NOW.replace(tzinfo=None)
        async with self.sessions() as db:
            db.add(CoordinatorTask(id=1, task_type="group_search", status="running", priority=0, attempts=1,
                                   started_at=naive - timedelta(minutes=30), created_at=naive))
            await db.commit()
            checks = await parser_insights.diagnose(db, heal=True, instant=NOW)
            task = await db.get(CoordinatorTask, 1)
        self.assertEqual(task.status, "pending")
        self.assertIn("stale_tasks_requeued", [item["code"] for item in checks])

    async def test_exhaustion_is_natural_and_lack_of_progress_is_technical(self):
        async with self.sessions() as db:
            db.add(GroupSearchRun(id=1, account_id=None, queries=["a"], position=1, status="running",
                                  started_at=(NOW - timedelta(hours=1)).isoformat(),
                                  filters={AUTOMATIC_PRESET: 4, NATIVE_CONTINUOUS: True},
                                  counters={"waiting_reason": "no_new_queries"}))
            db.add(GroupSearchRun(id=2, account_id=None, queries=["a", "b"], position=0, status="running",
                                  started_at=(NOW - timedelta(hours=1)).isoformat(),
                                  filters={AUTOMATIC_PRESET: 4}, counters={}))
            await db.commit()
            checks = {item["code"]: item for item in await parser_insights.diagnose(db, instant=NOW)}
        self.assertEqual(checks["search_exhausted"]["kind"], "natural")
        self.assertEqual(checks["search_stalled"]["kind"], "technical")

    async def test_searchbot_without_completed_steps_is_reported_as_hang(self):
        naive = NOW.replace(tzinfo=None)
        async with self.sessions() as db:
            db.add(GroupSearchRun(id=7, account_id=None, queries=["вахта"], position=0, status="running",
                                  started_at=(NOW - timedelta(hours=1)).isoformat(),
                                  filters={AUTOMATIC_PRESET: 4, SEARCH_BOT: True}, counters={}))
            await db.commit()
            checks = {item["code"]: item for item in await parser_insights.diagnose(db, instant=NOW)}
            self.assertEqual(checks["bot_stalled"]["kind"], "technical")
            self.assertEqual(checks["bot_stalled"]["runs"], [7])
            # A completed bot step within the window means the run moves.
            db.add(CoordinatorTask(id=3, task_type="group_search", module="bot", status="completed", priority=0,
                                   attempts=1, created_at=naive))
            db.add(CoordinatorTaskActivity(task_id=3, task_type="group_search", status="completed", attempt=1, duration_ms=1000,
                                           occurred_at=naive - timedelta(minutes=5)))
            await db.commit()
            codes = [item["code"] for item in await parser_insights.diagnose(db, instant=NOW)]
        self.assertNotIn("bot_stalled", codes)

    async def test_unproductive_hours_are_reported_as_exhaustion_not_failure(self):
        async with self.sessions() as db:
            db.add(GroupSearchRun(id=1, account_id=None, queries=["a", "b"], position=1, status="running",
                                  started_at=NOW.isoformat(), filters={AUTOMATIC_PRESET: 4}, counters={}))
            for index in range(25):
                db.add(NativeSearchHistory(preset_id=4, mode="contacts", phrase_key=f"фраза {index}", phrase="ф",
                                           completed_at=(NOW - timedelta(minutes=index)).isoformat(), new_groups=0,
                                           confirmed_new=0, metrics={"telegram": {"returned": 3}}))
            await db.commit()
            codes = {item["code"]: item["kind"] for item in await parser_insights.diagnose(db, instant=NOW)}
            stats = await parser_insights.native_statistics(db, 4, "contacts", NOW - timedelta(hours=1))
        self.assertEqual(codes["no_new_groups"], "natural")
        self.assertNotIn("search_empty", codes)
        self.assertEqual((stats["empty"], stats["productive"]), (0, 0))
        self.assertIsInstance(stats["empty"], int)

    async def test_missing_catalog_entries_are_flagged_only_after_the_ledger_watched_long_enough(self):
        async with self.sessions() as db:
            db.add(GroupSearchRun(id=1, account_id=None, queries=["a", "b"], position=1, status="running",
                                  started_at=NOW.isoformat(), filters={AUTOMATIC_PRESET: 4}, counters={}))
            for index in range(4):
                db.add(NativeSearchHistory(preset_id=4, mode="contacts", phrase_key=f"фраза {index}", phrase="ф",
                                           completed_at=(NOW - timedelta(minutes=10 * index)).isoformat(),
                                           new_groups=1, confirmed_new=1, metrics={"telegram": {"returned": 1}}))
            await db.commit()
            await parser_insights.sync_ledger(db, 4, NOW - timedelta(minutes=5))
            codes = [item["code"] for item in await parser_insights.diagnose(db, instant=NOW)]
            self.assertNotIn("catalog_not_growing", codes)
            parser_insights._state["first_synced"][4] = NOW - timedelta(hours=1)
            codes = [item["code"] for item in await parser_insights.diagnose(db, instant=NOW)]
            self.assertIn("catalog_not_growing", codes)


class VocabularyTests(unittest.TestCase):
    def test_words_typical_of_confirmed_groups_become_seeds(self):
        targets = ["Ремонт квартир Варшава", "Ремонт Вроцлав чат", "ремонт Краків", "Українці Гданськ"]
        others = ["Ремонт Москва", "Казино бонуси", "Казино 777"]
        learned = learned_terms(targets, others, known=["українці"])
        self.assertEqual(learned, ["ремонт"])  # 3 of 4 hits; places, generic and known words excluded

    def test_learned_seed_expands_into_short_city_phrases(self):
        options = {"queries": ["українці"], "target": {"keywords": ["українці"], "countries": ["Польща"]}}
        phrases = plan_phrases(options, {}, set(), expand=True, learned=["ремонт"])[0]
        self.assertTrue(any(terms(phrase).startswith("ремонт ") for phrase in phrases))
        self.assertTrue(all(len(terms(phrase).split()) <= 3 for phrase in phrases
                            if terms(phrase).startswith("ремонт")))

    def test_reordered_phrase_counts_as_already_executed(self):
        self.assertEqual(canonical("чат українці варшава"), canonical("українці варшава чат"))
        options = {"queries": ["варшава українці"], "target": {"keywords": ["українці"], "countries": ["Польща"]}}
        phrases = plan_phrases(options, {"українці варшава": 1}, set(), expand=False)[0]
        self.assertNotIn("варшава українці", phrases)


class GeographyTests(unittest.TestCase):
    def test_inflected_polish_cities_are_recognised(self):
        for text in ("Робота в Гданьську", "Praca w Gdańsku", "у Вроцлаві", "в Кракове", "Wrocławiu", "Łodzi"):
            self.assertEqual(infer_country(text), "PL", text)

    def test_foreign_cities_decide_only_when_nothing_else_matches(self):
        self.assertEqual(infer_country("Общение Саратов Энгельс"), "RU")
        self.assertEqual(infer_country("Батуми чат"), "GE")
        self.assertEqual(infer_country("Українці у Варшаві з Києва"), "PL")

    def test_ambiguous_words_are_not_places(self):
        for text in ("рівні можливості", "суми виплат", "Бар чат", "Люблино Чат", "Познание мира"):
            self.assertFalse(mentioned_countries(text), text)


class JournalTests(InsightsDatabase):
    async def test_histories_merge_by_time_and_filter_by_source_and_kind(self):
        import sqlite3
        from contextlib import closing
        from group_discovery_models import SEARCH_BOT, GroupSearchEvent, GroupSearchRun
        from parser_telegram_load import ParserFlood
        web, catalogs = (Path(self.directory.name) / name for name in ("web.db", "sources.db"))
        at = lambda minutes: (NOW - timedelta(minutes=minutes)).isoformat()
        with closing(sqlite3.connect(web)) as db, db:
            db.execute("CREATE TABLE request(id INTEGER PRIMARY KEY,at,status,provider,query,count)")
            db.executemany("INSERT INTO request VALUES(?,?,?,?,?,?)", [(1, at(9), "ok", "exa", "a", 3), (2, at(3), "quota", "exa", "b", 0)])
        with closing(sqlite3.connect(catalogs)) as db, db:
            db.execute("CREATE TABLE event(id INTEGER PRIMARY KEY,at,action,provider)")
            db.execute("INSERT INTO event VALUES(1,?,'found','github')", (at(5),))
        async with self.sessions() as db:
            for filters in ({}, {SEARCH_BOT: True}):
                run = GroupSearchRun(queries=["a"], filters=filters, status="running", position=0, counters={}, started_at=at(20))
                db.add(run)
                await db.flush()
                db.add(GroupSearchEvent(run_id=run.id, position=0, category="started", at=at(20 if filters else 8)))
            db.add(ParserFlood(account_id=10, method="ResolveUsernameRequest", at=(NOW - timedelta(minutes=1)).replace(tzinfo=None),
                               until=NOW.replace(tzinfo=None) + timedelta(hours=1), scope="individual", witnesses="7,8"))
            await db.commit()
            read = lambda *args: parser_insights.read_journal(db, web, catalogs, *args)
            everything = (await read())["items"]
            self.assertEqual([(row["source"], row["category"]) for row in everything], [
                ("telegram", "flood_wait"), ("web", "quota"), ("catalogs", "found"), ("telegram", "started"),
                ("web", "ok"), ("bot", "started")])
            self.assertEqual([row["category"] for row in (await read("web", "quota"))["items"]], ["quota"])
            self.assertEqual([row["source"] for row in (await read(None, "launch"))["items"]], ["telegram", "bot"])
            self.assertEqual([row["category"] for row in (await read(None, "work"))["items"]], ["found", "ok"])
            self.assertEqual((await parser_insights.read_journal(db, Path("absent.db"), None, "web"))["items"], [])


class InsightsRouteTests(InsightsDatabase):
    async def test_first_request_after_start_reads_preset_after_ledger_sync(self):
        """Перший запит після запуску синхронізує журнал (rollback + commit) і не падає з MissingGreenlet."""
        from fastapi import FastAPI
        from test_classification_queue_api import ASGITransport, AsyncClient

        async def get_db():
            async with self.sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(parser_insights.insights_router(get_db))
        self.items = [self.item(1, NOW - timedelta(minutes=5))]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/group-search/presets/4/insights")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn(4, parser_insights._state["synced"])
            self.assertEqual((await client.get("/api/group-search/presets/4/insights")).status_code, 200)

if __name__ == "__main__":
    unittest.main()

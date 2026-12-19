import asyncio
import csv
import json
import sqlite3
import subprocess
import sys
import unittest
from datetime import timedelta
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile
from io import BytesIO
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from fastapi import FastAPI
from telethon.errors import FloodWaitError

from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.contacts import SearchRequest
from telethon.tl.functions.messages import SearchGlobalRequest
from telethon.tl.types import (
    Channel, ChatBannedRights, DocumentAttributeCustomEmoji, InlineButtonTypeCallback, InputStickerSetEmpty,
    KeyboardButton, KeyboardButtonRow, KeyboardButtonStyle, MessageEntityTextUrl, ReplyInlineMarkup,
)

import test_classification_queue_api as fixtures
from group_discovery_telegram import GroupSearchInterrupted, channel_snapshot, discover_public_groups
from database import enable_foreign_keys
from group_discovery_models import DiscoveredGroup, GroupSearchPreset, GroupSearchRun
from group_discovery_api import group_discovery_router
from group_discovery_service import GroupDiscovery, normalized, now
from parser_catalog import import_rows, source_details
from parser_source_api import control_verification, queue_checks
from parser_source_registry import configure, control, init, state
from parser_web_api import bot_cursor, reconcile, router as web_router, schedule_bot_run, verification_stats, worker as web_worker
from parser_web_search import capture, configure as configure_web, connect, control as control_web, init as init_web
from models import CoordinatorControl, CoordinatorRestriction, CoordinatorTask, CoordinatorTaskActivity, TelegramAccount, TelegramAccountChat, TelegramSourcePermission
from sqlalchemy import delete, event, func, insert, select, update
from automation_control import set_automation
from telegram_service import DialogSyncError


ROOT = "/api/group-search"


def snapshot(group_id, name, rights):
    return {
        "id": group_id, "title": name, "username": f"group_{abs(group_id)}",
        "link": f"https://t.me/group_{abs(group_id)}", "description": "Вакансії у Швейцарії",
        "kind": "supergroup", "members": 50, "rights": dict.fromkeys(
            ("text", "photo", "video", "document", "link_previews"), rights,
        ), "account_rights": dict.fromkeys(("text", "photo", "video", "document", "link_previews")),
        "status": "open" if rights else "review" if rights is None else "closed", "slow_mode": 0,
        "membership_required": True, "admins_only": None, "advertising_allowed": None,
    }


class GroupDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_verification_waits_and_requeues_after_transient_task_failure(self):
        from group_discovery_models import WEB_VERIFICATION

        async with self.backend() as (client, _):
            await self.seed()
            instant = now()
            task_at = instant.replace(tzinfo=None)
            discovery = GroupDiscovery(SimpleNamespace(_insert_task=AsyncMock(return_value=SimpleNamespace(id=456))))
            async with self.sessions() as db:
                task = CoordinatorTask(id=123, account_id=1, task_type="group_search", module="verification", priority=1,
                                       status="failed", last_error="timeout", targeted=True,
                                       created_at=task_at, available_at=task_at)
                db.add(task)
                db.add(CoordinatorTask(id=456, account_id=1, task_type="group_search", status="pending", targeted=True, priority=1,
                                       created_at=task_at, available_at=task_at))
                await db.flush()
                run = GroupSearchRun(account_id=1, queries=["@fixture"], status="running", position=0,
                                     started_at=instant.isoformat(), task_id=task.id,
                                     filters={WEB_VERIFICATION: True}, counters={})
                db.add(run)
                await db.commit()
                run_id = run.id
            for delay in (0, 4, 5):
                with patch("group_discovery_service.now", return_value=instant + timedelta(minutes=delay)):
                    async with self.sessions() as db:
                        await discovery.prepare(db, {}, 1, verification_only=True)
                        saved = await db.get(GroupSearchRun, run_id)
                        self.assertEqual(saved.status, "running")
                        self.assertEqual(saved.position, 0)
                        self.assertEqual(saved.task_id, 456 if delay == 5 else None)
            discovery.coordinator._insert_task.assert_awaited_once()

    async def test_native_continuous_refills_then_waits_without_replaying(self):
        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            preset = (await self.api(client, "POST", "/presets", 201, json={
                "name": "Continuous fixture", "account_id": 1, "queries": ["astronomy"],
                "target": {"keywords": ["astronomy"]},
            })).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            self.search.return_value = []
            with patch("group_discovery_api.NATIVE_BATCH_SIZE", 1), patch("group_discovery_service.NATIVE_BATCH_SIZE", 1), patch(
                "parser_native_plan.variants", side_effect=lambda *_: iter(("astronomy chat", "stars club", "telescope club")),
            ):
                route = f"/presets/{preset['id']}/run?coordinated=true&continuous=true"
                await self.api(client, "POST", route, 201)
                await client.post("/api/coordinator/start")
                async with asyncio.timeout(30):
                    while True:
                        progress = (await self.api(client, "GET", f"/presets/{preset['id']}/search-summary")).json()
                        if progress["waiting_reason"] == "no_new_queries":
                            break
                        await asyncio.sleep(.2)
                self.assertEqual(progress["completed"], 4)
                self.assertEqual(progress["history_queries"], 4)
                # The interface shows when the automatic refill looks for new phrases again.
                self.assertGreater(progress["next_check_at"], now().isoformat())
                calls = [call.kwargs["query"] for call in self.search.await_args_list]
                self.assertEqual(len(calls), len(set(calls)))
                # The exhausted continuous search stays active and waits for new data instead of
                # ending; starting it again returns the same waiting run and replays nothing.
                again = (await self.api(client, "POST", route, 201)).json()
                self.assertEqual(again["status"], "running")
                self.assertEqual(progress["status"], "running")
                self.assertEqual(self.search.await_count, 4)

    async def test_parser_table_and_coordinator_use_only_chosen_native_accounts(self):
        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        coordinator = fixtures.main.account_coordinator
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            async with self.sessions() as db:
                db.add_all([TelegramAccount(id=2, name="Chosen", phone="000002", status="connected"),
                            TelegramAccount(id=3, name="Spare", phone="000003", status="connected"),
                            TelegramAccount(id=4, name="Offline", phone="000004", status="not_connected")])
                await db.commit()
            preset = (await self.api(client, "POST", "/presets", 201, json={
                "name": "Pool fixture", "account_id": 1, "queries": ["alpha", "beta"],
                "target": {"keywords": ["alpha", "beta"]},
            })).json()["id"]
            await self.api(web_client, "POST", f"/web/preset/{preset}")
            await self.api(web_client, "PUT", "/web/settings", json={"native_accounts": [2, 4], "verification_accounts": [1]})

            async def table(**query):
                rows = (await self.api(web_client, "GET", "/web/verification/accounts", params=query)).json()
                return [row["id"] for row in rows]

            # A chosen but disconnected account stays in the table with its status; others are hidden.
            self.assertEqual(await table(pool="native"), [2, 4])
            self.assertEqual(await table(all_accounts=True), [1, 2, 3])
            self.assertEqual(await table(), [1])

            route = f"/presets/{preset}/run?coordinated=true&continuous=true"
            await self.api(client, "POST", route, 201)
            async with self.sessions() as db:
                runs = list(await db.scalars(select(GroupSearchRun)))
            self.assertEqual({run.account_id for run in runs}, {2})
            first = runs[0].id

            await self.api(web_client, "PUT", "/web/settings", json={"native_accounts": [3]})
            self.assertEqual(await table(pool="native"), [3])
            async with self.sessions() as db:
                await GroupDiscovery(coordinator).prepare(db, coordinator.get_settings(), 2)
                old = await db.get(GroupSearchRun, first)
                # The deselected account gets no new task; its run and statistics remain in history.
                self.assertEqual((old.status, old.task_id, old.counters["waiting_reason"]),
                                 ("completed", None, "account_deselected"))
                self.assertFalse(await db.scalar(select(func.count()).select_from(CoordinatorTask)
                                                 .where(CoordinatorTask.account_id == 2)))
            await self.api(client, "POST", route, 201)
            async with self.sessions() as db:
                active = list(await db.scalars(select(GroupSearchRun).where(GroupSearchRun.status == "running")))
                self.assertEqual({run.account_id for run in active}, {3})
                # Phrases the deselected account never searched return to the plan for the chosen one.
                self.assertLessEqual({"alpha", "beta"}, {query for run in active for query in run.queries})
                self.assertIsNotNone(await db.get(GroupSearchRun, first))

    async def test_new_preset_keeps_parser_accounts_and_launches_once_after_finished_cycle(self):
        from parser_native_plan import store_phrase

        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            async with self.sessions() as db:
                db.add_all([TelegramAccount(id=2, name="Chosen", phone="000002", status="connected"),
                            TelegramAccount(id=3, name="Chosen 2", phone="000003", status="connected")])
                await db.commit()
            finished, fresh = [(await self.api(client, "POST", "/presets", 201, json={
                "name": name, "account_id": 1, "queries": [query], "target": {"keywords": [query]},
            })).json()["id"] for name, query in (("Finished", "alpha"), ("Fresh", "gamma"))]
            await self.api(web_client, "POST", f"/web/preset/{finished}")
            await self.api(web_client, "PUT", "/web/settings", json={"native_accounts": [2, 3], "verification_accounts": [1]})
            async with self.sessions() as db:
                await store_phrase(db, finished, "contacts", "alpha", now().isoformat(), {})
                await db.commit()
            with patch("parser_native_plan.variants", side_effect=lambda *_: iter(())):
                # The finished cycle has nothing new: the reason is returned and no run is created.
                exhausted = (await self.api(client, "POST", f"/presets/{finished}/run?coordinated=true&continuous=true", 201)).json()
                self.assertEqual((exhausted["status"], exhausted["waiting_reason"], exhausted["skipped_queries"]),
                                 ("waiting", "no_new_queries", 1))
                # A preset applied for the first time keeps the chosen parser accounts and stores them.
                await self.api(web_client, "POST", f"/web/preset/{fresh}")
                options = (await self.api(web_client, "GET", "/web/settings")).json()["options"]
                self.assertEqual((options["native_accounts"], options["preset_account_pools"][str(fresh)]["native_accounts"]),
                                 ([2, 3], [2, 3]))
                async with self.sessions() as db:
                    stored = await db.get(GroupSearchPreset, fresh)
                    self.assertEqual(stored.options["account_assignments"]["native"], [2, 3])
                route = f"/presets/{fresh}/run?coordinated=true&continuous=true"
                first = (await self.api(client, "POST", route, 201)).json()
                again = (await self.api(client, "POST", route, 201)).json()
            self.assertEqual((first["status"], again["id"]), ("running", first["id"]))
            async with self.sessions() as db:
                runs = list(await db.scalars(select(GroupSearchRun)))
            self.assertEqual(len(runs), 1)
            self.assertIn(runs[0].account_id, (2, 3))
            # Switching back restores the finished preset's own saved choice.
            await self.api(web_client, "POST", f"/web/preset/{finished}")
            self.assertEqual((await self.api(web_client, "GET", "/web/settings")).json()["options"]["native_accounts"], [2, 3])

    async def test_manual_run_of_deselected_account_moves_only_to_chosen_unrestricted_account(self):
        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        coordinator = fixtures.main.account_coordinator
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            async with self.sessions() as db:
                db.add_all([TelegramAccount(id=2, name="Restricted", phone="000002", status="connected"),
                            TelegramAccount(id=3, name="Chosen", phone="000003", status="connected"),
                            TelegramAccount(id=5, name="Old", phone="000005", status="connected")])
                db.add(CoordinatorRestriction(scope="account", subject_id=2, operation="", reason="rate_limit",
                                              retry_at=(now() + timedelta(hours=1)).replace(tzinfo=None)))
                await db.commit()
                run = GroupSearchRun(account_id=5, queries=["one", "two", "three", "four"], position=2, status="paused",
                                     started_at=now().isoformat(), filters={"kinds": ["group"]}, counters={"found": 7})
                db.add(run)
                await db.commit()
                run_id = run.id
            await self.api(web_client, "PUT", "/web/settings", json={"native_accounts": [2, 3]})

            async def tick():
                async with self.sessions() as db:
                    await GroupDiscovery(coordinator).prepare(db, coordinator.get_settings(), 2)

            async def state():
                async with self.sessions() as db:
                    row = await db.get(GroupSearchRun, run_id)
                    owners = list(await db.scalars(select(CoordinatorTask.account_id)
                                                   .where(CoordinatorTask.task_type == "group_search")))
                    return row.status, row.account_id, row.position, row.counters, owners

            with patch("group_discovery_service.CATALOG", web.with_name("catalog.db")), \
                    patch("group_discovery_service.WEB_DB", web):
                # A paused run is never resumed by the coordinator on its own.
                await tick()
                self.assertEqual((await state())[:2] + ((await state())[4],), ("paused", 5, []))
                # Resuming hands the unsearched queries to the chosen account; the restricted one is skipped.
                resumed = (await self.api(client, "POST", f"/runs/{run_id}/resume")).json()
                self.assertEqual((resumed["status"], resumed["account_id"], resumed["position"]), ("running", 3, 2))
                await tick()
                status, account, position, counters, owners = await state()
                self.assertEqual((status, account, position, owners), ("running", 3, 2, [3]))
                self.assertEqual((counters["found"], counters["previous_accounts"]), (7, [5]))
                # When no chosen account is available, the run waits instead of using an unchosen or restricted one.
                async with self.sessions() as db:
                    await db.execute(update(CoordinatorTask).values(status="completed"))
                    await db.commit()
                await self.api(web_client, "PUT", "/web/settings", json={"native_accounts": [2]})
                await tick()
                self.assertEqual((await state())[:2] + ((await state())[4],), ("paused", 3, [3]))
                await self.api(client, "POST", f"/runs/{run_id}/resume", 409)
                async with self.sessions() as db:
                    await db.execute(update(CoordinatorRestriction).values(
                        retry_at=(now() - timedelta(minutes=1)).replace(tzinfo=None),
                        recovered_at=now().replace(tzinfo=None)))
                    await db.commit()
                resumed = (await self.api(client, "POST", f"/runs/{run_id}/resume")).json()
                self.assertEqual((resumed["account_id"], resumed["counters"]["previous_accounts"]), (2, [5, 3]))
                events = [row["category"] for row in (await self.api(client, "GET", f"/runs/{run_id}/events")).json()]
                self.assertEqual(events.count("account_reassigned"), 2)
                self.assertIn("account_deselected", events)

    async def test_native_history_survives_reload_skips_claims_and_expands(self):
        from group_discovery_models import AUTOMATIC_PRESET, NATIVE_BATCH, NativeSearchHistory
        from parser_native_plan import backfill_native_history, native_plan, store_phrase

        async with self.backend(automation_on=False):
            async with self.sessions() as db:
                await self.seed()
                preset = GroupSearchPreset(name="Continuation", options={
                    "queries": ["astronomy Poland", "Astronomy Poland Polska", "community Warsaw"],
                    "target": {"keywords": ["astronomy", "community"], "countries": ["Polska", "Poland"]},
                })
                db.add(preset)
                await db.flush()
                stamp = now().isoformat()
                db.add(GroupSearchRun(
                    account_id=1, queries=["Astronomy Poland"], position=1, status="stopped",
                    filters={AUTOMATIC_PRESET: preset.id, NATIVE_BATCH: "old"},
                    started_at=stamp, finished_at=stamp, counters={"query_metrics": {"0": {"at": stamp}}},
                ))
                preset_id = preset.id
                await db.flush()
                await backfill_native_history(db)
                await backfill_native_history(db)
                await db.commit()
            async with self.sessions() as db:
                preset = await db.get(GroupSearchPreset, preset_id)
                self.assertEqual(await db.scalar(select(func.count()).select_from(NativeSearchHistory)), 1)
                self.assertEqual((await native_plan(db, preset))[0], ["community Warsaw"])
                db.add(GroupSearchRun(
                    account_id=1, queries=["community Warsaw"], position=0, status="paused",
                    filters={AUTOMATIC_PRESET: preset_id, NATIVE_BATCH: "claimed"},
                    started_at=stamp, counters={},
                ))
                await db.flush()
                self.assertFalse((await native_plan(db, preset))[0])
                phrases, _, _ = await native_plan(db, preset, expand=True, limit=2)
                self.assertEqual(len(phrases), 2)
                self.assertNotIn("Astronomy Poland Polska", phrases)
                await store_phrase(db, preset_id, "contacts", phrases[0], stamp, {"new": 1, "confirmed_new": 1})
                await db.commit()
            async with self.sessions() as db:
                preset = await db.get(GroupSearchPreset, preset_id)
                self.assertNotIn(phrases[0], (await native_plan(db, preset, expand=True, limit=20))[0])

    async def test_target_catalog_filters_before_paging_and_every_export(self):
        async with self.backend(automation_on=False) as (client, _):
            async with self.sessions() as db:
                preset = GroupSearchPreset(name="Synthetic catalog", options={
                    "queries": ["astronomy"], "target": {
                        "keywords": ["astronomy"], "categories": {"Science": ["astronomy"]},
                    },
                })
                db.add(preset)
                groups = [
                    ("warsaw", "Astronomy Warszawa", "PL", 160, True, True, False),
                    ("krakow", "Astronomy Kraków", "PL", 140, True, True, False),
                    ("commercial", "Astronomy Kraków advertising", "PL", 150, True, True, False),
                    ("wrong_country", "Astronomy Warsaw", "US", 170, True, True, False),
                    ("legacy", "Astronomy Warsaw", "PL", 160, None, None, None),
                    ("unknown_history", "Astronomy Warsaw", "PL", 155, True, None, False),
                    ("small", "Astronomy Warsaw", "PL", 9, True, True, False),
                    ("wrong_keywords", "Other subject Warsaw", "PL", 160, True, True, False),
                ]
                for index, (username, title, country, members, public, readable, join) in enumerate(groups, 1):
                    db.add(DiscoveredGroup(
                        id=-index, username=username, title=title, search_title=normalized(title),
                        kind="supergroup", status="open", members=members, geography=country, language="en",
                        first_seen_at="2026-02-02T10:00:00+00:00", checked_at="2026-02-03T11:00:00+00:00",
                        metadata_json={"public_access": public, "history_readable": readable,
                                       "join_to_send": join, "join_request": False,
                                       "rights": {"text": True}, "origins": [{"source": "Fixture"}]},
                    ))
                await db.commit()
            base = f"/presets/{preset.id}/catalog"
            default = (await self.api(client, "POST", base + "/query", json={})).json()
            self.assertEqual(default["total"], 6)
            self.assertEqual(default["counts"]["review"], 1)
            filters = {
                "categories": ["confirmed", "review"], "countries": ["Polska"], "cities": ["Варшава", "Krakow"],
                "topics": ["Science"], "languages": ["en"], "sources": ["Fixture"], "keywords": ["astronomy"],
                "stop_words": ["advertising"], "min_members": 100, "max_members": 165,
                "found_from": "2026-02-02", "found_to": "2026-02-02", "checked_from": "2026-02-03",
                "checked_to": "2026-02-03", "public_access": ["yes"], "history_readable": ["yes"],
                "text": ["yes"], "join_to_send": ["no"], "join_request": ["no"],
            }
            query = {"filters": filters, "sort": "members", "direction": "desc", "limit": 1, "offset": 1}
            page = (await self.api(client, "POST", base + "/query", json=query)).json()
            self.assertEqual((page["total"], [row["username"] for row in page["items"]]), (2, ["krakow"]))
            self.assertIn("Warszawa", page["facets"]["cities"])
            results = await self.api(client, "POST", base + "/export/txt", json=query)
            self.assertEqual(results.text, "@warsaw\n@krakow\n")
            selection = {"scope": "selected", "selected": ["id:-2", "id:-3", "id:-4", "id:-5", "id:-6"]}
            selected = await self.api(client, "POST", base + "/export/txt", json={**query, **selection})
            self.assertEqual(selected.text, "@krakow\n")
            export = await self.api(client, "POST", base + "/export/csv", json={**query, "scope": "confirmed"})
            self.assertEqual([row["Ім’я Telegram"] for row in csv.DictReader(export.text.lstrip("\ufeff").splitlines())],
                             ["warsaw", "krakow"])
            await self.api(client, "POST", base + "/export/csv", 204,
                           json={**query, "filters": {**filters, "categories": ["review"]}, "scope": "confirmed"})
            await self.api(client, "POST", base + "/query", 422,
                           json={"filters": {"min_members": 200, "max_members": 100}})

    async def test_bot_partitions_pool_and_repeats_using_per_action_permission(self):
        from parser_web_api import bot_token

        web = self.catalog.with_name("bot_pool.db")
        init_web(web)
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend(automation_on=False) as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            async with self.sessions() as db:
                db.add(TelegramAccount(id=2, name="Second", phone="000002", status="connected", enabled=True))
                await db.commit()
            preset = (await self.api(client, "POST", "/presets", 201, json={
                "name": "Bot pool", "account_id": 1, "queries": ["astronomy", "stars", "space"],
                "interval_minutes": 60, "target": {"keywords": ["astronomy", "stars", "space"]},
            })).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            await self.api(web_client, "PUT", "/web/settings", json={"bot_accounts": [1, 2]})
            instant = now()
            permission = {"evidence": "https://example.test/permission",
                          "valid_until": (instant + timedelta(hours=5)).isoformat(),
                          "free_initialization": True, "free_quota_refresh": True,
                          "page_cost": {"query": 1}, "search_cost": {"query": 1}}
            settings = {"user_confirmed": True, "pages": 2, "grant": permission}
            await self.api(web_client, "PUT", "/web/bot/settings?account_id=1", json=settings)
            async with self.sessions() as db:
                await set_automation(db, True)
            payload = {"authorized": True, "check_permissions": True, "pages": 2, "repeat": True}
            with patch("parser_web_api.session_authorizations", return_value={b"shared fixture authorization"}):
                duplicate = (await self.api(web_client, "POST", "/web/bot/start", json=payload)).json()
            self.assertIn("id", duplicate["accounts"][0])
            self.assertIn("авторизацію", duplicate["accounts"][1]["error"])
            result = (await self.api(web_client, "POST", "/web/bot/start", json=payload)).json()
            self.assertIn("id", result["accounts"][0])
            self.assertIn("error", result["accounts"][1])
            await self.api(web_client, "PUT", "/web/bot/settings?account_id=2", json=settings)
            result = (await self.api(web_client, "POST", "/web/bot/start", json=payload)).json()
            self.assertTrue(all("id" in row for row in result["accounts"]))
            async with self.sessions() as db:
                runs = list(await db.scalars(select(GroupSearchRun).order_by(GroupSearchRun.account_id)))
                self.assertEqual([(r.account_id, r.queries) for r in runs],
                                 [(1, ["astronomy", "space"]), (2, ["stars"])])
                runs[1].status = "paused"
                retry_id = runs[1].id
                bot_cursor(web, bot_token(runs[1]), {"blocked": True, "error": "bot_quota_exhausted",
                                                     "quota_checked_at": instant.isoformat()})
                await db.commit()
            with patch("parser_web_api.now", return_value=instant + timedelta(hours=2)):
                await schedule_bot_run(self.sessions, web)
                async with self.sessions() as db:
                    retry = await db.get(GroupSearchRun, retry_id)
                    self.assertEqual(retry.status, "running")
                    self.assertEqual(retry.counters["bot_quota_retry"], instant.isoformat())
            async with self.sessions() as db:
                await db.execute(update(GroupSearchRun).values(status="completed", finished_at=instant.isoformat()))
                await db.commit()
            with patch("parser_web_api.now", return_value=instant + timedelta(hours=2)):
                await schedule_bot_run(self.sessions, web)
                await schedule_bot_run(self.sessions, web)
                async with self.sessions() as db:
                    self.assertEqual(await db.scalar(select(func.count()).select_from(GroupSearchRun)), 4)
                    await db.execute(update(GroupSearchRun).values(status="completed", finished_at=instant.isoformat()))
                    await db.commit()
                await self.api(web_client, "POST", "/web/bot/pause")
                await schedule_bot_run(self.sessions, web)
                async with self.sessions() as db:
                    self.assertEqual(await db.scalar(select(func.count()).select_from(GroupSearchRun)), 4)
                    previous = await db.scalar(select(GroupSearchRun).where(GroupSearchRun.account_id == 1)
                                               .order_by(GroupSearchRun.id))
                    bot_cursor(web, bot_token(previous, position=1), {"done": True})
            later = (await self.api(web_client, "POST", "/web/bot/start", json={**payload, "repeat": False})).json()
            async with self.sessions() as db:
                first = await db.get(GroupSearchRun, later["accounts"][0]["id"])
                second = await db.get(GroupSearchRun, later["accounts"][1]["id"])
                self.assertEqual((first.queries, second.queries), (["astronomy"], ["stars"]))

    async def test_bot_settings_separate_operator_confirmation_and_current_action_permission(self):
        from group_discovery_models import AUTOMATIC_PRESET, SEARCH_BOT
        from parser_web_api import bot_token

        web = self.catalog.with_name("bot_settings.db")
        init_web(web)
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            preset = (await self.api(client, "POST", "/presets", 201, json={
                "name": "Bot fixture", "account_id": 1, "queries": ["first", "second"],
                "target": {"keywords": ["first", "second"]},
            })).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            async with self.sessions() as db:
                run = GroupSearchRun(id=31, account_id=1, queries=["first", "second"], status="paused", position=1,
                                     started_at=now().isoformat(),
                                     filters={SEARCH_BOT: 10, AUTOMATIC_PRESET: preset["id"]})
                db.add(run)
                await db.commit()
                token = bot_token(run)
            checkpoint = {"phase": "groups", "page": 3, "pages": 3, "total_pages": 11}
            bot_cursor(web, token, checkpoint)
            bot_cursor(web, "bot-dialog:1", {"ready": True})
            payload = {"authorized": True, "check_permissions": True, "pages": 1}
            await self.api(web_client, "POST", "/web/bot/start", 409, json=payload)
            settings = {"user_confirmed": True, "pages": 1, "grant": None}
            await self.api(web_client, "PUT", "/web/bot/settings", json=settings)
            no_grant = (await self.api(web_client, "GET", "/web/bot")).json()
            self.assertTrue(no_grant["user_confirmed"])
            self.assertTrue(no_grant["action_permission_confirmed"])
            await self.api(web_client, "POST", "/web/bot/start", 409, json=payload)
            checkpoint.update(message=42, signature="fixture")
            bot_cursor(web, token, checkpoint)
            self.assertEqual((await self.api(web_client, "POST", "/web/bot/start", json=payload)).json(), {"id": 31})
            await self.api(web_client, "POST", "/web/bot/pause")
            settings["grant"] = {"evidence": "https://example.test/permission",
                                 "valid_until": (now() + timedelta(hours=1)).isoformat(),
                                 "page_cost": {"next": 0}, "search_cost": {"next": 0}}
            await self.api(web_client, "PUT", "/web/bot/settings", json=settings)
            init_web(web)
            saved = (await self.api(web_client, "GET", "/web/bot/settings")).json()
            self.assertEqual(saved["confirmation_source"], "operator")
            self.assertEqual(saved["grant"]["page_cost"], {"next": 0})
            resumed = await self.api(web_client, "POST", "/web/bot/start", json=payload)
            self.assertEqual(resumed.json(), {"id": 31})
            self.assertEqual(bot_cursor(web, token), checkpoint)
            async with self.sessions() as db:
                await GroupDiscovery(fixtures.main.account_coordinator).recover(db)
            running = (await self.api(web_client, "GET", "/web/bot")).json()
            self.assertEqual((running["state"], running["position"], running["page"], running["page_limit"]),
                             ("running", 1, 3, 10))
            await self.api(web_client, "POST", "/web/bot/pause")
            await self.api(web_client, "POST", "/web/bot/stop")
            self.assertEqual(bot_cursor(web, token), checkpoint)
            self.assertEqual((await self.api(web_client, "POST", "/web/bot/start", json=payload)).json(), {"id": 31})
    async def test_roleless_module_accounts_survive_preset_switches(self):
        web = self.catalog.with_name("module_accounts.db")
        init_web(web)
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend(automation_on=False) as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            async with self.sessions() as db:
                db.add(TelegramAccount(id=2, name="Fixture 2", phone="000002", status="not_connected"))
                await db.commit()
            presets = [(await self.api(client, "POST", "/presets", 201, json={
                "name": label, "account_id": 1, "queries": [label],
                "target": {"keywords": [label]},
            })).json()["id"] for label in ("first", "second")]
            for preset, identities in zip(presets, ([1, 2], [2])):
                await self.api(web_client, "POST", f"/web/preset/{preset}")
                await self.api(web_client, "PUT", "/web/settings", json={
                    "native_accounts": identities, "verification_accounts": identities, "bot_account": identities[0],
                })
            await self.api(web_client, "POST", f"/web/preset/{presets[0]}")
            options = (await self.api(web_client, "GET", "/web/settings")).json()["options"]
            self.assertEqual((options["native_accounts"], options["verification_accounts"], options["bot_account"]),
                             ([1, 2], [1, 2], 1))
            state = (await client.get("/api/account-dashboard/1")).json()
            self.assertEqual({row["module"] for row in state["assignments"]}, {"native", "verification", "bot"})

    async def test_dispatcher_restores_explicit_start_but_respects_manual_pause_and_stop(self):
        async with self.backend() as (client, _):
            self.assertTrue((await client.post("/api/coordinator/start")).json()["running"])
            self.assertTrue((await client.post("/api/coordinator/pause")).json()["paused"])
        async with self.backend() as (client, _):
            status = (await client.get("/api/coordinator/status")).json()
            self.assertTrue(status["running"])
            self.assertEqual(status["pause_reason"], "manual")
            self.assertFalse((await client.post("/api/coordinator/stop")).json()["running"])
        async with self.backend() as (client, _):
            self.assertFalse((await client.get("/api/coordinator/status")).json()["running"])

    async def test_coordinator_balances_supported_pool_sizes_and_prevents_session_overlap(self):
        coordinator = fixtures.main.account_coordinator
        settings = {**coordinator.get_settings(), "task_queue_limit": 250}
        async with self.backend():
            async with self.sessions() as db:
                db.add_all(TelegramAccount(id=i, name=f"Fixture {i}", phone=f"fixture-{i}",
                                          status="connected", role="monitoring", enabled=False)
                           for i in range(1, 101))
                await db.commit()
                for size in (1, 5, 8, 20, 50, 100):
                    with self.subTest(size=size):
                        await db.execute(delete(CoordinatorTask))
                        await db.execute(update(TelegramAccount).values(enabled=TelegramAccount.id <= size))
                        await db.commit()
                        for seq in range(size * 2):
                            await coordinator._insert_task(db, "sync", None, chat_id=None,
                                                           dedupe_key=f"fixture-{seq}", settings=settings)
                        await db.commit()
                        counts = dict.fromkeys(range(1, size + 1), 0)
                        claimed_ids = set()
                        for _ in range(size * 2):
                            task = await coordinator.claim_task(db, ("sync",))
                            self.assertIsNotNone(task)
                            self.assertNotIn(task.id, claimed_ids)
                            claimed_ids.add(task.id)
                            counts[task.account_id] += 1
                            if size == 1 and len(claimed_ids) == 1:
                                self.assertIsNone(await coordinator.claim_task(db, ("sync",)))
                            await coordinator.finish_task(db, task.id, attempt=task.attempts, success=True)
                        self.assertEqual(set(counts.values()), {2})

    async def test_legacy_account_wait_keeps_owner_and_bot_checkpoint_and_recovers(self):
        from database import migrate_parser_cooldown
        from group_discovery_models import AUTOMATIC_PRESET, SEARCH_BOT
        from group_discovery_service import GroupDiscovery, SearchOptions, new_run
        from parser_web_api import bot_token, run_bot_page, store_bot_page
        from parser_targets import TargetCriteria

        coordinator = fixtures.main.account_coordinator
        web = self.catalog.with_name("scoped_web.db")
        init_web(web)
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            ids = (3, 4, 5, 6, 7, 8, 9, 10)
            deadline = (now() + timedelta(hours=4)).replace(tzinfo=None)
            stamp = now().replace(tzinfo=None)
            async with self.sessions() as db:
                db.add_all(TelegramAccount(id=i, name=f"Fixture {i}", phone=f"fixture-{i}",
                                           status="connected", role="monitoring") for i in ids)
                await db.commit()
            preset = (await self.api(client, "POST", "/presets", 201, json={
                "name": "Fixture", "account_id": 5, "queries": ["first", "second"],
                "target": {"keywords": ["first", "second"]},
            })).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            async with self.sessions() as db:
                old_task = CoordinatorTask(id=2142, task_type="group_search", account_id=9, status="pending",
                                           attempts=1, priority=10, targeted=True, last_error="rate_limit",
                                           available_at=deadline, created_at=stamp)
                db.add(old_task)
                await db.flush()
                db.add(CoordinatorTaskActivity(task_id=2142, attempt=1, task_type="group_search", account_id=9,
                                               status="retry", error_category="rate_limit", occurred_at=stamp,
                                               duration_ms=0))
                db.add(CoordinatorControl(id=1, pause_reason="rate_limit", paused_until=deadline))
                owner = await new_run(db, SearchOptions(account_id=9, queries=["@fixture_candidate"]))
                owner.task_id = 2142
                bot = GroupSearchRun(id=31, account_id=5, queries=["first", "second"] + [
                    f"unused {i}" for i in range(58)
                ], status="paused", position=1, started_at=now().isoformat(),
                    filters={SEARCH_BOT: 10, AUTOMATIC_PRESET: preset["id"]})
                db.add(bot)
                bot_id, token = bot.id, bot_token(bot)
                await db.commit()
            async with self.engine.begin() as connection:
                await migrate_parser_cooldown(connection)
            checkpoint = {"phase": "groups", "page": 3, "pages": 3, "total_pages": 11, "message": 20}
            target = TargetCriteria(keywords=["second"])
            store_bot_page(web, self.catalog, token, "second",
                           [{"url": f"https://t.me/fixture_group_{i}"} for i in range(30)],
                           checkpoint, target, {})
            bot_cursor(web, "bot-dialog:5", {"ready": True})
            state = (await self.api(web_client, "GET", "/web/bot")).json()
            self.assertEqual((state["id"], state["position"], state["queries"], state["page"],
                              state["total_pages"], state["found"]), (31, 1, 60, 3, 11, 30))
            await self.api(web_client, "POST", "/web/bot/start", json={"authorized": True, "pages": 10})
            self.assertEqual(bot_cursor(web, token), checkpoint)
            async with self.sessions() as db:
                await GroupDiscovery(coordinator).prepare(db, coordinator.get_settings(), 2)
                claimed = await coordinator.claim_task(db, ("group_search",))
                self.assertEqual(claimed.account_id, 5)
                self.assertNotEqual(claimed.id, 2142)
                claimed_id, attempt = claimed.id, claimed.attempts
                page_four = {**checkpoint, "page": 4, "pages": 4}
                with patch("parser_web_api.search_page", new_callable=AsyncMock, return_value=(
                    [{"url": "https://t.me/fixture_new_group"}], page_four,
                )) as page:
                    bot = await db.get(GroupSearchRun, bot_id)
                    await run_bot_page(db, claimed_id, bot, "fixture-5", target, {}, path=web, catalog=self.catalog)
                    self.assertEqual(page.await_args.args[:3], ("fixture-5", "second", checkpoint))
                await coordinator.finish_task(db, claimed_id, attempt=attempt, success=True)
                await GroupDiscovery(coordinator).prepare(db, coordinator.get_settings(), 2)
                await db.execute(update(CoordinatorTask).where(CoordinatorTask.account_id == 5,
                                 CoordinatorTask.status == "pending").values(available_at=stamp))
                await db.commit()
                following = await coordinator.claim_task(db, ("group_search",))
                await coordinator.fail_task(db, following.id, attempt=following.attempts,
                                            error=FloodWaitError(request=None, capture=60))
                self.assertIsNone(await db.get(CoordinatorControl, 1))
                self.assertEqual((await db.get(CoordinatorTask, 2142)).account_id, 9)
                await GroupDiscovery(coordinator).recover(db)
                self.assertEqual((await db.get(GroupSearchRun, bot_id)).status, "running")
                self.assertEqual((await db.get(GroupSearchRun, owner.id)).status, "running")
                await db.execute(update(CoordinatorRestriction).where(CoordinatorRestriction.subject_id == 9)
                                 .values(retry_at=stamp))
                await db.execute(update(CoordinatorTask).where(CoordinatorTask.id == 2142).values(available_at=stamp))
                await db.commit()
                self.assertIsNone(await coordinator.claim_task(db, ("group_search",)))
            with patch("coordinator_service.check_telegram_account", new_callable=AsyncMock,
                       return_value={"connected": True}) as probe:
                await coordinator.recover_account(self.sessions)
                probe.assert_awaited_once_with("fixture-9")
            async with self.sessions() as db:
                resumed = await coordinator.claim_task(db, ("group_search",))
                self.assertEqual((resumed.id, resumed.account_id), (2142, 9))
                self.assertIsNotNone(await db.get(CoordinatorRestriction, ("account", 5, "")))
            self.assertEqual(bot_cursor(web, token), page_four)
            state = (await self.api(web_client, "GET", "/web/bot")).json()
            self.assertEqual((state["position"], state["page"], state["found"]), (1, 4, 31))
    async def test_bot_history_reads_existing_messages_and_queues_unique_groups(self):
        from parser_search_bot import HISTORY_BATCH, HISTORY_PROVIDER

        def message(message_id, body, *, outgoing=False, buttons=None, entities=()):
            return SimpleNamespace(id=message_id, out=outgoing, raw_text=body, buttons=buttons,
                                   get_entities_text=lambda _: entities)

        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        dispatching = False
        app.include_router(web_router(web, self.sessions, dispatch_ready=lambda: dispatching))
        click = AsyncMock()
        next_button = SimpleNamespace(text="➡️", button=SimpleNamespace(type=InlineButtonTypeCallback(b"next")),
                                      click=click)
        fake = AsyncMock()
        mixed = "Результаты\n👥 Astronomy · Linked stars\n📢 Astronomy · @other_channel\n👥 @helper_bot"
        link_offset = len(mixed[:mixed.index("Linked stars")].encode("utf-16-le")) // 2
        entity = MessageEntityTextUrl(link_offset, len("Linked stars"), "https://t.me/stars_group")
        batches = iter([
            [message(index, "Введіть запит", buttons=[[next_button]]) for index in range(1, HISTORY_BATCH + 1)],
            [message(31, "Группы\nAstronomy · @sky_group\nКанал: @sky_channel"),
             message(32, mixed + "\n👥 Astronomy · @sky_group", entities=[(entity, "Linked stars")]),
             message(33, "👥 Astronomy · @outgoing_name", outgoing=True)],
        ])

        async def read_messages(_peer, *, limit, offset_id, reverse):
            self.assertEqual(limit, HISTORY_BATCH)
            self.assertTrue(reverse)
            if offset_id:
                progress = (await self.api(web_client, "GET", "/web/bot/history")).json()
                self.assertEqual((progress["messages"], progress["found"], progress["task_state"]),
                                 (HISTORY_BATCH, 0, "running"))
            return next(batches)

        fake.get_messages.side_effect = read_messages
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            body = {"name": "History fixture", "account_id": 1, "queries": ["astronomy"],
                    "target": {"keywords": ["astronomy"]}}
            preset = (await self.api(client, "POST", "/presets", 201, json=body)).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            await self.api(web_client, "POST", "/web/bot/history/start", 409, json={"authorized": True})
            with (
                patch("parser_web_api.WEB_DB", web),
                patch("parser_web_api.CATALOG", self.catalog),
                patch("parser_search_bot.TelegramClient", return_value=fake),
                patch("parser_search_bot.ACTION_DELAY", 0),
            ):
                dispatching = True
                await self.api(web_client, "POST", "/web/bot/history/start", json={"authorized": True})
                dispatching = False
                waiting = (await self.api(web_client, "GET", "/web/bot/history")).json()
                self.assertEqual(waiting["wait_reason"], "coordinator_not_running")
                dispatching = True
                await client.post("/api/coordinator/start")
                async with asyncio.timeout(24):
                    while True:
                        result = (await self.api(web_client, "GET", "/web/bot/history")).json()
                        if result["state"] == "completed":
                            break
                        await asyncio.sleep(.1)
            self.assertEqual((result["messages"], result["found"], result["duplicates"], result["queued"]),
                             (HISTORY_BATCH + 3, 2, 0, 2))
            self.assertEqual([call.kwargs["offset_id"] for call in fake.get_messages.await_args_list],
                             [0, HISTORY_BATCH])
            self.assertTrue(all(call.kwargs["reverse"] for call in fake.get_messages.await_args_list))
            self.assertIsNone((await self.api(web_client, "GET", "/web/bot")).json()["id"])
            fake.send_message.assert_not_awaited()
            click.assert_not_awaited()
            with closing(connect(web)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM request WHERE provider=?",
                                            (HISTORY_PROVIDER,)).fetchone()[0], 1)
                self.assertEqual({row[0] for row in db.execute("SELECT username FROM pending")},
                                 {"sky_group", "stars_group"})

    async def test_bot_skip_preserves_legacy_checkpoint_and_next_keyword(self):
        from group_discovery_models import SEARCH_BOT
        from parser_web_api import bot_cursor, bot_token

        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend(automation_on=False), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as client:
            await self.seed()
            async with self.sessions() as db:
                run = GroupSearchRun(account_id=1, queries=["first", "second"], position=0,
                                     status="paused", filters={SEARCH_BOT: 10}, started_at=now().isoformat())
                db.add(run)
                await db.commit()
                token = bot_token(run)
            bot_cursor(web, token, {"inflight": True})
            state = (await self.api(client, "GET", "/web/bot")).json()
            self.assertEqual((state["keyword"], state["error"]), ("first", "unconfirmed_action"))
            await self.api(client, "POST", "/web/bot/skip")
            state = (await self.api(client, "GET", "/web/bot")).json()
            self.assertEqual((state["state"], state["position"], state["keyword"]), ("paused", 1, "second"))
            self.assertEqual(bot_cursor(web, token), {"inflight": True})

    async def test_bot_resume_reports_coordinator_cooldown_without_touching_checkpoint(self):
        from group_discovery_models import AUTOMATIC_PRESET, SEARCH_BOT
        from group_discovery_service import SearchOptions, new_run
        from parser_web_api import bot_token

        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            preset = (await self.api(client, "POST", "/presets", 201, json={
                "name": "Bot fixture", "account_id": 1, "queries": ["first", "second"],
                "target": {"keywords": ["first", "second"]},
            })).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            until = now() + timedelta(hours=2)
            async with self.sessions() as db:
                run = await new_run(db, SearchOptions(account_id=1, queries=["first", "second"]))
                run.status, run.position = "paused", 1
                run.filters = {**run.filters, AUTOMATIC_PRESET: preset["id"], SEARCH_BOT: 10}
                db.add(CoordinatorControl(id=1, pause_reason="rate_limit", paused_until=until.replace(tzinfo=None)))
                await db.commit()
                run_id, token = run.id, bot_token(run)
            checkpoint = {"phase": "groups", "page": 3, "pages": 3, "total_pages": 11, "message": 20}
            bot_cursor(web, token, checkpoint)
            bot_cursor(web, "bot-dialog:1", {"ready": True})
            control_web("running", web)
            state = (await self.api(web_client, "GET", "/web/bot")).json()
            self.assertEqual((state["id"], state["state"], state["position"], state["page"], state["wait_reason"]),
                             (run_id, "paused", 1, 3, "telegram_cooldown"))
            self.assertIsNotNone(state["retry_at"])
            self.assertFalse(state["action_permission_confirmed"])
            payload = {"authorized": True, "pages": 10}
            denied = await self.api(web_client, "POST", "/web/bot/start", 409, json=payload)
            self.assertIn("Курсор бота збережено", denied.json()["detail"])
            self.assertEqual(bot_cursor(web, token), checkpoint)
            with closing(connect(web)) as db:
                self.assertEqual(db.execute("SELECT state FROM config").fetchone()[0], "running")
                self.assertEqual(db.execute("SELECT count(*) FROM request").fetchone()[0], 0)
            async with self.sessions() as db:
                await db.execute(update(CoordinatorControl).values(paused_until=(now() - timedelta(seconds=1)).replace(tzinfo=None)))
                await db.commit()
            resumed = await self.api(web_client, "POST", "/web/bot/start", json=payload)
            self.assertEqual(resumed.json()["id"], run_id)
            self.assertEqual(bot_cursor(web, token), checkpoint)
            self.assertEqual((await self.api(web_client, "GET", "/web/bot")).json()["state"], "running")

    async def test_stopped_bot_recovers_original_pending_action(self):
        from group_discovery_models import AUTOMATIC_PRESET, SEARCH_BOT
        from group_discovery_service import SearchOptions, new_run
        from parser_web_api import bot_cursor, bot_token

        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            preset = (await self.api(client, "POST", "/presets", 201, json={
                "name": "Bot fixture", "account_id": 1, "queries": ["astronomy"],
                "target": {"keywords": ["astronomy"]},
            })).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            async with self.sessions() as db:
                old = await new_run(db, SearchOptions(account_id=1, queries=["astronomy"]))
                old.status = "stopped"
                old.filters = {**old.filters, AUTOMATIC_PRESET: preset["id"], SEARCH_BOT: 1}
                token = bot_token(old)
                run_id = old.id
                await db.commit()
            pending = {"inflight": True, "pending": {"action": "query", "threshold": 17}}
            bot_cursor(web, token, {**pending, "blocked": True, "error": "service_limit"})
            self.assertFalse((await self.api(web_client, "GET", "/web/bot")).json()["can_skip"])
            await self.api(web_client, "POST", "/web/bot/skip", 409)
            await self.api(web_client, "POST", "/web/bot/start", 409, json={"authorized": True, "pages": 1})
            self.assertEqual(bot_cursor(web, token)["error"], "service_limit")
            bot_cursor(web, token, {**pending, "blocked": True, "error": "group_filter_missing"})
            state = (await self.api(web_client, "GET", "/web/bot")).json()
            self.assertEqual((state["state"], state["can_skip"]), ("stopped", True))
            result = await self.api(web_client, "POST", "/web/bot/start", json={"authorized": True, "pages": 1})
            self.assertEqual(result.json()["id"], run_id)
            self.assertEqual(bot_cursor(web, token), pending)
            state = (await self.api(web_client, "GET", "/web/bot")).json()
            self.assertEqual((state["state"], state["uncertain"], state["can_skip"]), ("running", True, False))

    async def test_search_bot_persists_pages_deduplicates_and_exports(self):
        from parser_search_bot import BOT_PROVIDER
        from parser_web_api import bot_cursor, bot_token
        from telethon.tl.types import ButtonTypeDefault, ReplyKeyboardMarkup

        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        group_filter = KeyboardButton("\u2067👥\ufe0f\u2069", InlineButtonTypeCallback(b"fixture-group"))
        channel_filter = KeyboardButton("📣", InlineButtonTypeCallback(b"fixture-channel"))
        next_page = KeyboardButton("➡️", InlineButtonTypeCallback(b"fixture-next"))
        menu = SimpleNamespace(id=22, out=False, raw_text="Search · @unfiltered_name",
                               buttons=None, reply_markup=ReplyInlineMarkup([KeyboardButtonRow([group_filter, channel_filter])]),
                               get_entities_text=lambda _: [])
        first = SimpleNamespace(id=22, out=False, raw_text="Группы\nPage 1/2\nAstronomy · @sky_group\n📣 @sky_channel",
                                buttons=None, reply_markup=ReplyInlineMarkup([KeyboardButtonRow([next_page])]),
                                get_entities_text=lambda _: [])
        second = SimpleNamespace(id=22, out=False, raw_text="Группы\nСтраница 2/2\nAstronomy · @sky_group\nStars · @stars_group",
                                 buttons=[], get_entities_text=lambda _: [])
        empty = SimpleNamespace(id=26, out=False, raw_text="No groups found",
                                buttons=[], get_entities_text=lambda _: [])
        fake = AsyncMock()
        fake.is_user_authorized.return_value = True
        ready = SimpleNamespace(id=20, out=False, raw_text="Menu",
                                reply_markup=ReplyKeyboardMarkup([KeyboardButtonRow([
                                    KeyboardButton("👤My", ButtonTypeDefault()),
                                ])]))
        fake.send_message.side_effect = [SimpleNamespace(id=19), SimpleNamespace(id=21), SimpleNamespace(id=25)]
        fake.get_messages.side_effect = [[], [ready], [], [menu], menu, [], [first], first, [], [second],
                                         [second], [second], [empty]]

        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            body = {"name": "Bot fixture", "account_id": 1, "queries": ["astronomy", "stars"],
                    "target": {"keywords": ["astronomy", "stars"]}}
            preset = (await self.api(client, "POST", "/presets", 201, json=body)).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            await self.api(web_client, "POST", "/web/bot/start", 422, json={"authorized": False, "pages": 10})
            self.assertEqual((await self.api(web_client, "POST", "/web/bot/accounts/confirm")).json(), {"confirmed": 1})
            with (
                patch("parser_web_api.WEB_DB", web),
                patch("parser_web_api.CATALOG", self.catalog),
                patch("parser_search_bot.TelegramClient", return_value=fake),
                patch("parser_search_bot.ACTION_DELAY", 0),
            ):
                with patch("parser_web_api.authorize_bot_action", new_callable=AsyncMock, return_value=None):
                    await self.api(web_client, "POST", "/web/bot/start",
                                   json={"authorized": True, "check_permissions": True, "pages": 10})
                    await client.post("/api/coordinator/start")
                    async with asyncio.timeout(24):
                        while (await self.api(web_client, "GET", "/web/bot")).json()["state"] != "completed":
                            await asyncio.sleep(.1)
            self.assertEqual([call.args[1] for call in fake.send_message.await_args_list], ["/start", "astronomy", "stars"])
            self.assertEqual([(call.args[0].msg_id, call.args[0].data) for call in fake.await_args_list],
                             [(22, b"fixture-group"), (22, b"fixture-next")])
            await self.api(web_client, "GET", "/web/bot/usernames", 204)
            state = (await self.api(web_client, "GET", "/web/bot")).json()
            self.assertEqual((state["found"], state["duplicates"], state["position"]), (2, 1, 2))
            self.assertEqual(state["new_groups"], 2)
            self.assertEqual((state["totals"]["found"], state["totals"]["duplicates"], state["totals"]["queued"]),
                             (2, 1, 2))
            async with self.sessions() as db:
                finished = await db.get(GroupSearchRun, state["id"])
                checkpoint = bot_cursor(web, bot_token(finished, position=0))
                empty_checkpoint = bot_cursor(web, bot_token(finished, position=1))
            self.assertEqual((checkpoint["page"], checkpoint["total_pages"], checkpoint["done"]), (2, 2, True))
            self.assertEqual((empty_checkpoint["pages"], empty_checkpoint["done"]), (0, True))
            with closing(connect(web)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM request WHERE provider=?", (BOT_PROVIDER,)).fetchone()[0], 2)
                self.assertEqual({row[0] for row in db.execute("SELECT username FROM pending")}, {"sky_group", "stars_group"})
            async with self.sessions() as db:
                stamp = now().isoformat()
                db.add(DiscoveredGroup(id=-1000001, title="Astronomy", search_title="astronomy", username="sky_group",
                                       kind="supergroup", status="closed", metadata_json={"rights": {"text": False}},
                                       first_seen_at=stamp, checked_at=stamp))
                await db.commit()
            response = await self.api(web_client, "GET", "/web/bot/usernames")
            self.assertEqual(response.content, b"@sky_group\n")
            with closing(connect(web)) as db, db:
                db.execute("UPDATE web_candidate SET outcome='unavailable', reason='telegram_group_unavailable', name=NULL "
                           "WHERE name='sky_group'")
            response = await self.api(web_client, "GET", "/web/bot/usernames")
            self.assertEqual(response.content, b"@sky_group\n")

    async def test_username_export_500_1000_10000(self):
        app = FastAPI()

        async def db_dependency():
            async with self.sessions() as db:
                yield db

        app.include_router(group_discovery_router(db_dependency, self.catalog.with_name("empty-web.db")))
        stamp = now().isoformat()
        async with self.backend(automation_on=False):
            async with self.sessions() as db:
                preset = GroupSearchPreset(name="Synthetic export", options={"queries": ["astronomy"]})
                db.add(preset)
                await db.execute(insert(DiscoveredGroup), [
                    {"id": -n, "username": f"scope_{n}", "title": "Astronomy group",
                     "search_title": "astronomy group", "kind": "supergroup", "status": "open",
                     "metadata_json": {"rights": {"text": True}, "join_request": n == 1},
                     "first_seen_at": stamp, "checked_at": stamp}
                    for n in range(1, 10001)
                ])
                await db.commit()
            base = f"{ROOT}/presets/{preset.id}/usernames"
            async with fixtures.AsyncClient(transport=fixtures.ASGITransport(app=app), base_url="http://test") as client:
                listing = (await client.get(f"{ROOT}/presets/{preset.id}/catalog?view=manual_access")).json()
                self.assertEqual((listing["counts"]["confirmed"], listing["counts"]["manual_access"]), (9999, 1))
                self.assertEqual([item["username"] for item in listing["items"]], ["scope_1"])
                empty = await client.post(base, json={"scope": "selected"})
                self.assertEqual(empty.status_code, 204)
                self.assertNotIn("Content-Disposition", empty.headers)
                for total in (500, 1000, 10000):
                    data = ({"scope": "selected", "selected": [f"id:{-n}" for n in range(1, total + 1)]}
                            if total != 10000 else {"scope": "preset"})
                    preview = await client.post(base, json={**data, "preview": True})
                    self.assertEqual(preview.json(), {"count": total})
                    result = await client.post(base, json=data)
                    self.assertEqual(result.status_code, 200)
                    self.assertIn("attachment", result.headers["Content-Disposition"])
                    self.assertEqual(set(result.text.splitlines()), {f"@scope_{n}" for n in range(1, total + 1)})
                    self.assertEqual(result.text.count("\n"), total)

    backend = fixtures.ClassificationQueueAPITests.backend
    make_queue = fixtures.ClassificationQueueAPITests.make_queue

    async def asyncSetUp(self):
        await fixtures.ClassificationQueueAPITests.asyncSetUp(self)
        event.listen(self.engine.sync_engine, "connect", enable_foreign_keys)
        self.search = self.enterContext(patch("group_discovery_service.discover_public_groups", new_callable=AsyncMock))
        self.catalog = Path(self.enterContext(TemporaryDirectory())) / "catalog.db"
        self.enterContext(patch("group_discovery_service.CATALOG", self.catalog))
        self.enterContext(patch("group_discovery_api.CATALOG", self.catalog))

    async def seed(self):
        async with self.sessions() as db:
            db.add(TelegramAccount(id=1, name="Test", phone="000001", status="connected", role=None))
            await db.commit()

    async def api(self, client, method, endpoint, status=200, **kwargs):
        response = await client.request(method, ROOT + endpoint, **kwargs)
        self.assertEqual(response.status_code, status, response.text)
        return response

    async def wait(self, client, status):
        async with asyncio.timeout(18):
            while True:
                rows = (await self.api(client, "GET", "/runs")).json()
                if rows and rows[0]["status"] == status:
                    return rows[0]
                await asyncio.sleep(.1)

    async def test_public_search_dedup_permissions_and_exports(self):
        async with self.backend() as (client, _):
            await self.seed()
            self.search.side_effect = [
                [snapshot(-101, "Відкрита група", True), snapshot(-102, "Закрита група", False)],
                [snapshot(-101, "Актуальна назва", True), snapshot(-103, "Невідомі права", None)],
            ]
            run = (await self.api(client, "POST", "/runs", 201, json={
                "account_id": 1, "queries": ["пошук один", "ПОШУК ОДИН", "пошук два"],
                "filters": {"min_members": 40, "geography": "Швейцарія"},
            })).json()
            self.assertEqual(len(run["queries"]), 2)
            self.assertTrue((await client.post("/api/coordinator/start")).json()["running"])
            done = await self.wait(client, "completed")
            self.assertEqual(done["position"], 2)
            self.assertEqual(done["counters"]["duplicates"], 1)
            groups = (await self.api(client, "GET", "/groups")).json()
            self.assertEqual([(row["id"], row["title"]) for row in groups["items"]], [(-101, "Актуальна назва")])
            self.assertEqual((await self.api(client, "GET", "/groups?view=all")).json()["total"], 3)
            self.assertEqual((await self.api(client, "GET", "/groups/-101")).json()["queries"], ["пошук два", "пошук один"])
            for kind in ("txt", "csv", "xlsx"):
                response = await self.api(client, "POST", f"/export/{kind}", json={"all_filtered": True})
                content = response.content
                if kind == "xlsx":
                    with ZipFile(BytesIO(content)) as archive:
                        content = archive.read("xl/worksheets/sheet1.xml")
                self.assertIn(b"https://t.me/group_101", content)
                self.assertNotIn(b"https://t.me/group_102", content)
                self.assertNotIn(b"https://t.me/group_103", content)
            result = await self.api(client, "POST", "/batch/catalog", json={"ids": [-101]})
            self.assertEqual(result.json()["count"], 1)
            result = await self.api(client, "POST", "/batch/catalog", json={"ids": [-101]})
            self.assertEqual(result.json()["count"], 0)
            async with self.sessions() as db:
                self.assertEqual(await db.scalar(select(func.count()).select_from(TelegramSourcePermission)), 0)
                self.assertEqual(await db.scalar(select(func.count()).select_from(TelegramAccountChat)), 0)
            self.search.side_effect = [[snapshot(-101, "Права змінено", False)]]
            await self.api(client, "POST", "/batch/recheck", json={"ids": [-101], "account_id": 1})
            await self.wait(client, "completed")
            self.assertEqual((await self.api(client, "GET", "/groups")).json()["total"], 0)
            self.assertEqual((await self.api(client, "GET", "/groups?view=closed&q=ПРАВА ЗМІНЕНО")).json()["total"], 1)

    async def test_catalog_matches_join_search_and_export_requires_account_right(self):
        import_rows(self.catalog, [{"type": "chat", "username": "group_101", "title": "Вакансії",
                                   "language": "ru", "measured_at": "2026-11-29T00:00:00Z"}], source_details("tgsonar"))
        async with self.backend() as (client, _):
            await self.seed()
            result = (await self.api(client, "GET", "/catalog?q=робота&language=ru")).json()
            self.assertEqual(result["items"][0]["username"], "group_101")
            row = snapshot(-101, "Вакансії", True)
            row["account_rights"]["text"] = True
            other = snapshot(-102, "Інші вакансії", True)
            self.search.return_value = [row, other]
            await self.api(client, "POST", "/runs", 201, json={"account_id": 1, "queries": ["робота"]})
            await client.post("/api/coordinator/start")
            await self.wait(client, "completed")
            self.assertEqual(self.search.await_args.kwargs["catalog_usernames"], ["group_101"])
            confirmed = (await self.api(client, "GET", "/catalog")).json()["items"][0]["verification"]
            self.assertEqual((confirmed["status"], confirmed["text"], confirmed["account_text"]), ("open", True, True))
            response = await self.api(client, "POST", "/export/txt", json={"confirmed_only": True, "all_filtered": True})
            self.assertIn("tgsonar.com", response.text)
            self.assertIn("group_101", response.text)
            self.assertNotIn("group_102", response.text)

    async def test_legacy_case_duplicates_hidden_from_search_and_export(self):
        async with self.backend(automation_on=False) as (client, _):
            async with self.sessions() as db:
                for key, name, checked in (
                    (-101, "Group_Case", "2026-11-28T00:00:00+00:00"),
                    (-102, "group_case", "2026-11-29T00:00:00+00:00"),
                ):
                    meta = snapshot(key, name, True)
                    meta.update(username=name, link="https://t.me/" + name)
                    db.add(DiscoveredGroup(id=key, title=name, search_title=name.lower(), username=name,
                                           kind="supergroup", status="open", metadata_json=meta,
                                           first_seen_at=checked, checked_at=checked))
                await db.commit()
            result = (await self.api(client, "GET", "/groups?view=all&q=GROUP_CASE")).json()
            self.assertEqual([row["id"] for row in result["items"]], [-102])
            exported = await self.api(client, "POST", "/export/txt", json={"all_filtered": True, "view": "all"})
            self.assertEqual(exported.text.strip(), "https://t.me/group_case")
            async with self.sessions() as db:
                self.assertEqual(await db.scalar(select(func.count()).select_from(DiscoveredGroup)), 2)

    async def test_source_scheduler_persists_and_pauses_its_own_verification(self):
        registry = self.catalog.with_name("registry.db")
        init(registry)
        configure("Telegram groups", [], 60, 1, registry)
        control("start", registry)
        import_rows(self.catalog, [{"type": "group", "username": "scheduled_fixture"}], source_details("tgsonar"))
        async with self.backend() as (client, _):
            await self.seed()
            await queue_checks(self.sessions, registry, self.catalog)
            stored = state(registry)
            self.assertEqual(stored["verification_offset"], 1)
            run, = (await self.api(client, "GET", "/runs")).json()
            self.assertEqual(run["queries"], ["@scheduled_fixture"])
            await control_verification(self.sessions, stored["verification_run"], "pause")
            self.assertEqual((await self.api(client, "GET", "/runs")).json()[0]["status"], "paused")
            await control_verification(self.sessions, stored["verification_run"], "stop")
            self.assertEqual((await self.api(client, "GET", "/runs")).json()[0]["status"], "stopped")
            self.search.assert_not_awaited()

    async def test_restart_continues_running_searches_and_keeps_manual_pauses(self):
        from group_discovery_models import SEARCH_BOT

        async with self.backend(automation_on=False) as (client, _):
            await self.seed()
            async with self.sessions() as db:
                db.add(GroupSearchRun(id=1, account_id=1, queries=["перший", "другий"], filters={},
                                     status="running", position=1, started_at=now().isoformat(), counters={}))
                db.add(GroupSearchRun(id=2, account_id=1, queries=["третій"], filters={},
                                     status="paused", position=0, started_at=now().isoformat(), counters={}))
                db.add(GroupSearchRun(id=3, account_id=1, queries=["бот"], filters={SEARCH_BOT: 1},
                                     status="running", position=0, started_at=now().isoformat(), counters={}))
                await db.commit()
        async with self.backend(automation_on=False) as (client, _):
            self.search.assert_not_awaited()
            rows = {row["id"]: row for row in (await self.api(client, "GET", "/runs")).json()}
            # A search the user left running continues from its position; a manual pause stays;
            # a manual @en_SearchBot run, which spends the bot's limited searches, waits for the user.
            self.assertEqual((rows[1]["position"], rows[1]["status"]), (1, "running"))
            self.assertEqual(rows[2]["status"], "paused")
            self.assertEqual(rows[3]["status"], "paused")
            run_id = 1
            await self.api(client, "POST", f"/runs/{run_id}/pause")
            await self.api(client, "POST", f"/runs/{run_id}/resume")
            await self.api(client, "POST", f"/runs/{run_id}/pause")
            await self.api(client, "POST", f"/runs/{run_id}/stop")
            final = {row["id"]: row["status"] for row in (await self.api(client, "GET", "/runs")).json()}
            self.assertEqual(final[run_id], "stopped")
            self.search.assert_not_awaited()

    async def test_floodwait_holds_the_same_account_and_persists_event(self):
        async with self.backend() as (client, _):
            await self.seed()
            self.search.side_effect = DialogSyncError("rate_limit", 60)
            run = (await self.api(client, "POST", "/runs", 201, json={"account_id": 1, "queries": ["пошук"]})).json()
            await client.post("/api/coordinator/start")
            async with asyncio.timeout(10):
                while True:
                    events = (await self.api(client, "GET", f"/runs/{run['id']}/events")).json()
                    if any(event["category"] == "rate_limit" for event in events):
                        break
                    await asyncio.sleep(.1)
                while not (await client.get("/api/coordinator/status")).json()["paused"]:
                    await asyncio.sleep(.1)
            self.search.assert_awaited_once()
            self.assertEqual(self.search.await_args.args[0], "000001")
            self.assertEqual((await self.api(client, "GET", "/runs")).json()[0]["position"], 0)
            await self.api(client, "POST", f"/runs/{run['id']}/stop")

    async def test_web_verification_separates_queue_admission_from_preset_confirmation(self):
        web = self.catalog.with_name("verification_web.db")
        init_web(web)
        configure_web({"verification_account": 1, "target": {"keywords": ["astronomy"], "languages": ["ru"]},
                       "target_filters": {"min_members": 100, "max_members": 200, "check_rights": True}}, web)
        with closing(connect(web)) as db, db:
            db.execute("INSERT INTO request(id,provider,query,at,cycle,status) VALUES(1,'wikimedia','fixture',?,'fixture','ok')",
                       (now().isoformat(),))
            names = capture(db, 1, [f"https://t.me/group_{value}" for value in (101, 102, 103, 104)], {})
            db.executemany("INSERT INTO pending(request_id,username) VALUES(1,?)", ((name,) for name in names))
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend(automation_on=False) as (client, _), fixtures.AsyncClient(
                transport=fixtures.ASGITransport(app=app), base_url="http://test") as web_client:
            await self.seed()
            before = (await self.api(web_client, "GET", "/web/verification")).json()
            self.assertEqual((before["eligible_queued"], before["confirmed"]), (4, 0))
            await client.put("/api/coordinator/automation", json={"enabled": True})
            await self.api(web_client, "POST", "/web/verification/start")
            await reconcile(self.sessions, web, self.catalog)
            run = (await self.api(client, "GET", "/runs")).json()[0]
            self.assertEqual((run["filters"]["min_members"], run["filters"]["max_members"]), (100, 200))
            self.assertFalse(run["filters"]["check_rights"])

            async def lookup(_phone, *, username, check_rights, **_kwargs):
                self.assertFalse(check_rights)
                identifier = int(username.split("_")[-1])
                title = "Astronomy" if identifier == 103 else "Astronomy учёные"
                row = snapshot(-identifier, title, False)
                row.update(description="", members=99 if identifier == 102 else 150,
                           public_access=identifier != 104)
                if identifier == 104:
                    row["status"] = "unavailable"
                return [row]

            self.search.side_effect = lookup
            await client.post("/api/coordinator/start")
            async with asyncio.timeout(30):
                while (await self.api(client, "GET", "/runs")).json()[0]["status"] != "completed":
                    await asyncio.sleep(.1)
            await reconcile(self.sessions, web, self.catalog)
            data = (await self.api(web_client, "GET", "/web/verification")).json()
            self.assertEqual((data["queued"], data["processed"], data["confirmed"], data["manual_access"],
                              data["rejected"], data["unconfirmed"]), (0, 4, 1, 1, 1, 1))
            self.assertEqual(data["reasons"], {"target_members": 1})
            self.assertEqual(data["review_reasons"], {"target_missing_evidence": 1})
            with closing(connect(web)) as db, db:
                # Simulate the records persisted by the previous unavailable classification.
                db.execute("UPDATE web_candidate SET outcome='unavailable', reason='telegram_group_unavailable', name=NULL "
                           "WHERE name='group_104'")
                db.execute("UPDATE web_identity SET telegram_id=NULL WHERE telegram_id=-104")
            historical = (await self.api(web_client, "GET", "/web/verification")).json()
            self.assertEqual((historical["confirmed"], historical["manual_access"], historical["rejected"]), (1, 1, 1))

    async def test_web_verification_resumes_and_web_sources_run_during_floodwait(self):
        from models import CoordinatorTask
        from parser_search_bot import HISTORY_PROVIDER
        from parser_web_search import engine_config, record_web_checks, tick
        from parser_source_registry import ADAPTERS, tick as catalog_tick
        from unittest.mock import Mock

        web = self.catalog.with_name("verification_web.db")
        registry = self.catalog.with_name("source_registry.db")
        init(registry)
        configure("astronomy", ["github"], 60, path=registry)
        control("start", registry)
        init_web(web)
        configure_web({"verification_account": 1, "target": {
            "keywords": ["astronomy"], "providers": {"wikimedia": 2, "telediscover": 2},
        }}, web)
        engine_config("wikimedia", True, 2, None, False, False, web)
        control_web("running", web)
        with closing(connect(web)) as db, db:
            db.execute("INSERT INTO request(id,provider,query,at,cycle,status) VALUES(1,'wikimedia','fixture',?,'fixture','ok')",
                       (now().isoformat(),))
            names = capture(db, 1, ["https://t.me/group_101"], {})
            db.executemany("INSERT INTO pending(request_id,username) VALUES(1,?)", ((name,) for name in names))
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))

        async def db_dependency():
            async with self.sessions() as db:
                yield db

        app.include_router(group_discovery_router(db_dependency, web))
        async with self.backend() as (client, _), fixtures.AsyncClient(
                transport=fixtures.ASGITransport(app=app), base_url="http://test") as web_client:
            await self.seed()
            self.search.side_effect = [DialogSyncError("rate_limit", 3), [snapshot(-101, "Astronomy", True)]]
            await self.api(web_client, "POST", "/web/verification/start")
            await reconcile(self.sessions, web, self.catalog)
            coordinator = fixtures.main.account_coordinator
            settings = {**coordinator.get_settings(), "task_max_retries": 0}
            with patch.object(coordinator, "get_settings", return_value=settings):
                await client.post("/api/coordinator/start")
                async with asyncio.timeout(18):
                    while not (await client.get("/api/coordinator/status")).json()["paused"]:
                        await asyncio.sleep(.05)
                    urls = Mock(return_value=[])
                    await asyncio.to_thread(tick, web, self.catalog, urls=urls)
                    urls.assert_called_once()
                    with closing(connect(web)) as db, db:
                        request = db.execute("""INSERT INTO request(provider,query,at,cycle,status)
                            VALUES('telediscover','fixture',?,'fixture','ok')""", (now().isoformat(),)).lastrowid
                        capture(db, request, [{"url": "https://t.me/web_astronomy", "kind": "supergroup",
                                                "title": "Astronomy", "description": "Astronomy and telescopes",
                                                "members": 250, "language": "en"}], {})
                        bot_request = db.execute("""INSERT INTO request(provider,query,at,cycle,status)
                            VALUES(?,'fixture',?,'fixture','ok')""", (HISTORY_PROVIDER, now().isoformat())).lastrowid
                        capture(db, bot_request, ["https://t.me/web_astronomy"], {})
                    await asyncio.to_thread(record_web_checks, web)
                    during_wait = (await self.api(web_client, "GET", "/web/verification")).json()
                    self.assertEqual(during_wait["web"]["confirmed"], 1)
                    self.assertGreater(during_wait["web"]["rate_per_minute"], 0)
                    adapter = Mock(return_value=([], ""))
                    with patch.dict(ADAPTERS, github=adapter):
                        await asyncio.to_thread(catalog_tick, registry, self.catalog)
                    adapter.assert_called_once()
                    self.assertEqual(self.search.await_count, 1)
                    while (await self.api(client, "GET", "/runs")).json()[0]["status"] != "completed":
                        await asyncio.sleep(.1)
            await reconcile(self.sessions, web, self.catalog)
            self.assertEqual(self.search.await_count, 2)
            self.assertEqual((await self.api(web_client, "GET", "/web/verification")).json()["web"]["telegram_confirmed"], 1)
            bot_export = await self.api(web_client, "GET", "/web/bot/usernames")
            self.assertEqual(bot_export.content, b"@web_astronomy\n")
            async with self.sessions() as db:
                preset = GroupSearchPreset(name="Web-only fixture", options={"queries": ["astronomy"]})
                db.add(preset)
                first, second = list(await db.scalars(select(CoordinatorTask)
                    .where(CoordinatorTask.task_type == "group_search").order_by(CoordinatorTask.id)))
                await db.commit()
            with patch("group_discovery_api.CATALOG", self.catalog):
                uri = f"/presets/{preset.id}"
                target_items = (await self.api(web_client, "GET", uri + "/catalog")).json()["items"]
                web_group = next(item for item in target_items if item["username"] == "web_astronomy")
                self.assertEqual(web_group["verification_source"], "telediscover")
                exported = await self.api(web_client, "POST", uri + "/usernames", json={"scope": "preset"})
                self.assertIn(b"@web_astronomy\n", exported.content.splitlines(keepends=True))
            self.assertEqual(first.account_id, second.account_id)
            self.assertGreaterEqual((second.started_at - first.finished_at).total_seconds(), 4)

    async def test_web_evidence_arriving_after_dispatch_skips_telegram_lookup(self):
        from group_discovery_models import WEB_VERIFICATION
        from group_discovery_service import GroupDiscovery
        from models import CoordinatorTask
        from parser_web_search import WEB_DB

        web = self.catalog.with_name(WEB_DB.name)
        init_web(web)
        with closing(connect(web)) as db, db:
            request_id = db.execute("""INSERT INTO request(provider,query,at,cycle,status)
                VALUES('telediscover','fixture',?,'fixture','ok')""", (now().isoformat(),)).lastrowid
            capture(db, request_id, [{"url": "https://t.me/late_evidence", "kind": "supergroup",
                                     "title": "Astronomy", "description": "Astronomy and telescopes",
                                     "members": 250, "language": "en"}], {})
        async with self.backend():
            await self.seed()
            async with self.sessions() as db:
                task = CoordinatorTask(task_type="group_search", status="running", priority=0,
                                       account_id=1, created_at=now().replace(tzinfo=None))
                db.add(task)
                await db.flush()
                run = GroupSearchRun(account_id=1, task_id=task.id, status="running", queries=["@late_evidence"],
                                     filters={"target": {"keywords": ["astronomy"]}, WEB_VERIFICATION: True},
                                     started_at=now().isoformat(), counters={})
                db.add(run)
                await db.commit()
                run_id = run.id
                task_data = SimpleNamespace(id=task.id, account_id=1)
                with closing(connect(web)) as local, local:
                    local.execute("INSERT INTO pending VALUES(?,?,?)", (request_id, "late_evidence", run_id))
                    local.execute("UPDATE config SET run_id=? WHERE id=1", (run_id,))
                await GroupDiscovery(None).search_task(db, task_data)
                result = await db.get(GroupSearchRun, run_id)
                self.assertEqual((result.status, result.position), ("completed", 1))
                self.assertEqual(result.counters["candidate_outcomes"]["0"]["outcome"], "web_resolved")
            await reconcile(self.sessions, web, self.catalog)
        self.search.assert_not_awaited()
        with closing(connect(web)) as db:
            self.assertIsNone(db.execute("SELECT run_id FROM pending WHERE username='late_evidence'").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM candidate_completion").fetchone()[0], 0)

    async def test_verification_pool_runs_above_ordinary_dispatch_limit(self):
        from group_discovery_service import GroupDiscovery
        from parser_web_api import verification_state

        coordinator = fixtures.main.account_coordinator
        discovery = GroupDiscovery(coordinator)
        web = self.catalog.with_name("parallel_verification.db")
        init_web(web)
        configure_web({"verification_accounts": [1, 2, 3, 4]}, web)
        verification_state(web, "running")
        started = set()
        available_started = asyncio.Event()
        recovered_started = asyncio.Event()
        finish = asyncio.Event()

        async def lookup(phone, *, username, **kwargs):
            self.assertNotIn(phone, {account for account, _ in started})
            self.assertNotIn(username, {name for _, name in started})
            started.add((phone, username))
            if len(started) == 3:
                available_started.set()
            if phone == "000004":
                recovered_started.set()
            await finish.wait()
            return []

        async def prepare(db, settings, slots):
            await discovery.prepare(db, settings, None, verification_only=True)

        self.search.side_effect = lookup
        async with self.backend():
            async with self.sessions() as db:
                db.add_all(TelegramAccount(id=i, name=f"Fixture {i}", phone=f"{i:06}", status="connected")
                           for i in range(1, 5))
                db.add(CoordinatorRestriction(scope="account", subject_id=4, operation="", reason="rate_limit",
                                              retry_at=(now() + timedelta(minutes=5)).replace(tzinfo=None)))
                await db.commit()
            with closing(connect(web)) as local, local:
                local.execute("""INSERT INTO request(id,provider,query,at,cycle,status)
                    VALUES(1,'wikimedia','fixture',?,'fixture','ok')""", (now().isoformat(),))
                local.executemany("INSERT INTO pending(request_id,username) VALUES(1,?)",
                                  ((f"fixture_group_{i}",) for i in range(3)))
            with closing(sqlite3.connect(web)) as locked:
                locked.execute("BEGIN IMMEDIATE")
                await reconcile(self.sessions, web, self.catalog, batch_limit=None)
                async with self.sessions() as db:
                    self.assertEqual(await db.scalar(select(func.count()).select_from(GroupSearchRun)), 0)
                locked.rollback()
            await reconcile(self.sessions, web, self.catalog, batch_limit=None)
            # Keep one pre-pool batch in the legacy slot to exercise migration-free expansion.
            with closing(connect(web)) as local, local:
                run_id, started_at = local.execute(
                    "SELECT run_id, started_at FROM verification_batch ORDER BY run_id LIMIT 1",
                ).fetchone()
                local.execute("UPDATE config SET run_id=? WHERE id=1", (run_id,))
                local.execute("UPDATE candidate_verification SET run_started_at=? WHERE id=1", (started_at,))
                local.execute("DELETE FROM verification_batch WHERE run_id=?", (run_id,))
            self.assertEqual(coordinator.get_settings()["task_concurrency"], 2)
            try:
                with closing(sqlite3.connect(web)) as locked:
                    locked.execute("BEGIN IMMEDIATE")
                    await coordinator.start_dispatch(self.sessions, {"group_search": discovery.search_task}, prepare=prepare,
                                                     parallel_verification=True)
                    await asyncio.wait_for(available_started.wait(), timeout=12)
                    locked.rollback()
                self.assertEqual({phone for phone, _ in started}, {"000001", "000002", "000003"})
                with closing(connect(web)) as local, local:
                    local.execute("INSERT INTO pending(request_id,username) VALUES(1,'fixture_group_3')")
                with patch("coordinator_service.check_telegram_account", new_callable=AsyncMock) as check:
                    check.return_value = {"connected": True}
                    async with self.sessions() as db:
                        await db.execute(update(CoordinatorRestriction).where(CoordinatorRestriction.subject_id == 4)
                                         .values(retry_at=now().replace(tzinfo=None) - timedelta(seconds=1)))
                        await db.commit()
                    async with asyncio.timeout(12):
                        while not recovered_started.is_set():
                            await reconcile(self.sessions, web, self.catalog, batch_limit=None)
                            await asyncio.sleep(.2)
                    check.assert_awaited_once_with("000004")
                self.assertEqual(len(started), 4)
            finally:
                finish.set()
                await coordinator.stop_dispatch()
            await reconcile(self.sessions, web, self.catalog, batch_limit=None)
            with closing(connect(web)) as local:
                self.assertEqual(local.execute("SELECT count(*) FROM candidate_completion").fetchone()[0], 4)

    async def test_verification_dispatch_with_paused_manual_search_and_large_pool(self):
        from time import process_time
        from group_discovery_models import WEB_VERIFICATION
        from group_discovery_service import SearchOptions, new_run
        from parser_web_api import verification_state
        from parser_web_search import verification_owners

        async with self.backend():
            async with self.sessions() as db:
                await db.execute(insert(TelegramAccount), [
                    {"id": i, "name": f"Fixture {i}", "phone": f"{i:06}", "status": "connected"}
                    for i in range(1, 5002)
                ])
                manual = await new_run(db, SearchOptions(account_id=5001, queries=["paused keyword"]))
                manual.status = "paused"
                await db.commit()
            app = FastAPI()
            for count in (1, 6, 10, 50, 100, 500, 5000):
                with self.subTest(accounts=count):
                    web = self.catalog.with_name(f"dispatch_{count}.db")
                    init_web(web)
                    identifiers = list(range(1, count + 1))
                    if count > 1:
                        identifiers[-1] = 5001
                    if count == 5000:
                        app.include_router(web_router(web, self.sessions))
                        async with fixtures.AsyncClient(transport=fixtures.ASGITransport(app=app),
                                                        base_url="http://test") as client:
                            await self.api(client, "PUT", "/web/settings", json={"verification_accounts": identifiers})
                    else:
                        configure_web({"verification_accounts": identifiers}, web)
                    verification_state(web, "running")
                    names = [f"fixture_{count}_{i}" for i in range(60)]
                    with closing(connect(web)) as local, local:
                        local.execute("""INSERT INTO request(id,provider,query,at,cycle,status)
                            VALUES(1,'wikimedia','fixture',?,'fixture','ok')""", (now().isoformat(),))
                        local.executemany("INSERT INTO pending(request_id,username) VALUES(1,?)",
                                          ((name,) for name in names))
                    start, cpu = perf_counter(), process_time()
                    await reconcile(self.sessions, web, self.catalog, batch_limit=4)
                    elapsed, cpu_seconds = perf_counter() - start, process_time() - cpu
                    owners = verification_owners(web)
                    self.assertEqual(len(owners), 10 * min(4, count))
                    self.assertEqual(len(set(owners.values())), min(4, count))
                    self.assertNotIn(5001, owners.values())
                    await reconcile(self.sessions, web, self.catalog, batch_limit=4)
                    self.assertEqual(verification_owners(web), owners)
                    async with self.sessions() as db:
                        runs = await db.scalars(select(GroupSearchRun).where(GroupSearchRun.status == "running"))
                        for run in runs:
                            self.assertTrue(run.filters.get(WEB_VERIFICATION))
                            run.status = "stopped"
                        self.assertEqual((await db.get(GroupSearchRun, manual.id)).status, "paused")
                        await db.commit()
                    print(f"DISPATCH {count}: {len(owners)} unique candidates, "
                          f"{elapsed * 1000:.1f} ms wall, {cpu_seconds * 1000:.1f} ms CPU", flush=True)

    async def test_verification_pool_throughput_and_candidate_ownership(self):
        from time import perf_counter
        from group_discovery_service import GroupDiscovery
        from parser_web_api import verification_state
        coordinator = fixtures.main.account_coordinator
        discovery = GroupDiscovery(coordinator)
        settings = {**coordinator.get_settings(), "task_concurrency": 8}
        # Each pool starts with ready accounts, independent of the previous pool's request spacing.
        pools = (range(1, 2), range(2, 7), range(7, 17))
        async with self.backend():
            async with self.sessions() as db:
                db.add_all(TelegramAccount(id=i, name=f"Fixture {i}", phone=f"{i:06}", status="connected")
                           for pool in pools for i in pool)
                await db.commit()
            for pool in pools:
                count = len(pool)
                with self.subTest(accounts=count):
                    web = self.catalog.with_name(f"pool_{count}.db")
                    init_web(web)
                    configure_web({"verification_accounts": list(pool)}, web)
                    verification_state(web, "running")
                    seen = {}
                    active = peak = claimed = 0

                    async def lookup(phone, *, username, **kwargs):
                        nonlocal active, peak
                        self.assertNotIn(username, seen)
                        seen[username] = int(phone)
                        active += 1
                        peak = max(peak, active)
                        await asyncio.sleep(.075)
                        active -= 1
                        return [snapshot(-int(username.split("_")[-1]), "Astronomy group", True)]

                    self.search.side_effect = lookup
                    links = [f"https://t.me/group_{count * 100 + i}" for i in range(20)]
                    with closing(connect(web)) as local, local:
                        for request in (1, 2):
                            local.execute("""INSERT INTO request(id,provider,query,at,cycle,status)
                                VALUES(?,'wikimedia','fixture',?,'fixture','ok')""", (request, now().isoformat()))
                            names = capture(local, request, links, {})
                            local.executemany("INSERT INTO pending(request_id,username) VALUES(?,?)",
                                              ((request, name) for name in names))

                    async def execute(task):
                        async with self.sessions() as db:
                            await discovery.search_task(db, task)
                            await coordinator.finish_task(db, task.id, attempt=task.attempts, success=True)

                    start = perf_counter()
                    async with asyncio.timeout(75):
                        while len(seen) < 20:
                            await reconcile(self.sessions, web, self.catalog)
                            tasks = []
                            async with self.sessions() as db:
                                await discovery.prepare(db, settings, count)
                                for _ in range(min(count, settings["task_concurrency"])):
                                    task = await coordinator.claim_task(db, ("group_search",), settings=settings)
                                    if task is None:
                                        break
                                    tasks.append(task)
                            if not tasks:
                                continue
                            claimed = max(claimed, len(tasks))
                            await asyncio.gather(*(execute(task) for task in tasks))
                    await reconcile(self.sessions, web, self.catalog)
                    elapsed = perf_counter() - start
                    # Parser tasks in flight are bounded by what the shared Telegram pace serves
                    # within one task's budget; more would only return each other to the queue.
                    from parser_telegram_load import parser_capacity
                    self.assertEqual(claimed, min(count, settings["task_concurrency"], parser_capacity(None, now())))
                    self.assertGreaterEqual(peak, min(count, 2))
                    self.assertLessEqual(peak, claimed)
                    self.assertEqual(set(seen.values()), set(pool))
                    with closing(connect(web)) as local:
                        self.assertEqual(dict(local.execute("SELECT * FROM verification_owner")), seen)
                        self.assertEqual(local.execute("SELECT count(*) FROM candidate_completion").fetchone()[0], 20)
                        self.assertEqual(local.execute("SELECT count(*) FROM pending").fetchone()[0], 0)
                    print(f"POOL {count}: 20 unique checks in {elapsed:.3f}s, {20 / elapsed:.2f} checks/s, "
                          f"claimed {claimed}, simulated lookup peak {peak}", flush=True)

    async def test_catalog_verification_progresses_while_web_backlog_is_nonempty(self):
        from parser_web_api import verification_state
        from parser_targets import TargetCriteria

        web = self.catalog.with_name("mixed_sources.db")
        init_web(web)
        target = TargetCriteria(keywords=["astronomy"])
        configure_web({"target": target.model_dump(), "verification_accounts": [1]}, web)
        verification_state(web, "running")
        import_rows(self.catalog, [{"username": name, "title": "Astronomy group", "type": "group"}
                                   for name in ("catalog_fixture", "web_fixture_0")], source_details("tgsonar"))
        with closing(connect(web)) as local, local:
            local.execute("INSERT INTO request(id,provider,query,at,cycle,status) VALUES(1,'wikimedia','fixture',?,'fixture','ok')",
                          (now().isoformat(),))
            names = capture(local, 1, [{"url": f"https://t.me/web_fixture_{i}", "title": "Astronomy group"}
                                       for i in range(12)], {}, target=target, filters={})
            local.executemany("INSERT INTO pending(request_id,username) VALUES(1,?)", ((name,) for name in names))
        async with self.backend():
            await self.seed()
            await reconcile(self.sessions, web, self.catalog)
            async with self.sessions() as db:
                run = await db.scalar(select(GroupSearchRun))
                self.assertEqual(len(run.queries), 10)
                self.assertIn("@catalog_fixture", run.queries)
                self.assertEqual(len(set(run.queries)), 10)
            with closing(connect(web)) as local:
                self.assertEqual(local.execute("SELECT count(*) FROM pending WHERE run_id IS NULL").fetchone()[0], 3)

    def test_idle_paused_bot_does_not_reserve_account_for_verification(self):
        from group_discovery_models import AUTOMATIC_PRESET, SEARCH_BOT
        from parser_web_api import verification_busy_accounts

        paused = SimpleNamespace(account_id=1, status="paused", task_id=None,
                                 filters={SEARCH_BOT: 10, AUTOMATIC_PRESET: 9})
        claimed = SimpleNamespace(account_id=2, status="paused", task_id=4, filters=paused.filters)
        manual = SimpleNamespace(account_id=3, status="paused", task_id=None, filters={})
        self.assertEqual(verification_busy_accounts([paused, claimed, manual], 3), {2, 3})

    async def test_verification_dispatches_while_existing_batch_is_rate_limited(self):
        from group_discovery_models import WEB_VERIFICATION
        from group_discovery_service import SearchOptions, add_event, new_run
        from parser_web_api import verification_state
        from parser_web_search import verification_owners

        web = self.catalog.with_name("verification_recovery.db")
        init_web(web)
        configure_web({"verification_accounts": [1, 2]}, web)
        verification_state(web, "running")
        async with self.backend():
            await self.seed()
            async with self.sessions() as db:
                db.add(TelegramAccount(id=2, name="Fixture 2", phone="000002", status="connected"))
                await db.flush()
                waiting = await new_run(db, SearchOptions(account_id=1, queries=["@already_assigned"]))
                waiting.filters = {**waiting.filters, WEB_VERIFICATION: True}
                failed = await new_run(db, SearchOptions(account_id=2, queries=["old search"]))
                failed.status = "paused"
                add_event(db, failed, "permanent")
                db.add(CoordinatorRestriction(scope="account", subject_id=1, operation="", reason="rate_limit",
                                              retry_at=(now() + timedelta(hours=1)).replace(tzinfo=None)))
                await db.commit()
            with closing(connect(web)) as local, local:
                local.execute("""INSERT INTO request(id,provider,query,at,cycle,status)
                    VALUES(1,'wikimedia','fixture',?,'fixture','ok')""", (now().isoformat(),))
                local.execute("INSERT INTO pending(request_id,username) VALUES(1,'new_candidate')")
                local.execute("INSERT INTO verification_owner VALUES('already_assigned',1)")
            await reconcile(self.sessions, web, self.catalog, batch_limit=1)
            await reconcile(self.sessions, web, self.catalog, batch_limit=1)
            self.assertEqual(verification_owners(web), {"already_assigned": 1, "new_candidate": 2})
            async with self.sessions() as db:
                runs = list(await db.scalars(select(GroupSearchRun).order_by(GroupSearchRun.id)))
                self.assertEqual([(run.account_id, run.status, run.queries) for run in runs], [
                    (1, "running", ["@already_assigned"]), (2, "paused", ["old search"]),
                    (2, "running", ["@new_candidate"]),
                ])

    async def test_web_worker_retains_enabled_idle_verification_on_startup(self):
        from parser_web_api import verification_state
        web = self.catalog.with_name("idle_verification.db")
        init_web(web)
        verification_state(web, "running")
        with patch("parser_web_api.run_periodic", new_callable=AsyncMock):
            async with web_worker(self.sessions, web, self.catalog):
                self.assertEqual(verification_state(web)["state"], "running")

    async def test_verification_pool_preserves_floodwait_owner(self):
        from group_discovery_service import GroupDiscovery
        from parser_web_api import verification_state
        coordinator = fixtures.main.account_coordinator
        discovery = GroupDiscovery(coordinator)
        settings = {**coordinator.get_settings(), "task_max_retries": 0}
        web = self.catalog.with_name("pool_wait.db")
        init_web(web)
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend(), fixtures.AsyncClient(transport=fixtures.ASGITransport(app=app),
                                                        base_url="http://test") as client:
            await self.seed()
            async with self.sessions() as db:
                db.add(TelegramAccount(id=2, name="Fixture 2", phone="000002", status="connected"))
                await db.commit()
            await self.api(client, "PUT", "/web/settings", 422, json={"verification_accounts": [1] * 11})
            await self.api(client, "PUT", "/web/settings", 422, json={"verification_accounts": [1, 1]})
            await self.api(client, "PUT", "/web/settings", json={"verification_accounts": [1, 2]})
            verification_state(web, "running")
            with closing(connect(web)) as local, local:
                local.execute("""INSERT INTO request(id,provider,query,at,cycle,status)
                    VALUES(1,'wikimedia','fixture',?,'fixture','ok')""", (now().isoformat(),))
                names = capture(local, 1, ["https://t.me/group_101", "https://t.me/group_102"], {})
                local.executemany("INSERT INTO pending(request_id,username) VALUES(1,?)", ((name,) for name in names))
            await reconcile(self.sessions, web, self.catalog)
            async with self.sessions() as db:
                await discovery.prepare(db, settings, 2)
                task = await coordinator.claim_task(db, ("group_search",), settings=settings)
                self.assertEqual(task.account_id, 1)
                with patch.object(coordinator, "get_settings", return_value=settings):
                    await coordinator.fail_task(db, task.id, attempt=task.attempts, error=DialogSyncError("rate_limit", 60))
                self.assertIsNone(await coordinator.claim_task(db, ("group_search",), settings=settings))
            statuses = (await self.api(client, "GET", "/web/verification/accounts")).json()
            self.assertEqual([(row["state"], row["assigned"]) for row in statuses], [("rate_limit", 1), ("waiting", 1)])
            self.assertIsNotNone(statuses[0]["retry_at"])
            self.assertIsNotNone(statuses[0]["last_limited_at"])
            self.assertIsNone(statuses[1]["last_limited_at"])
            async with web_worker(self.sessions, web, self.catalog):
                # A backend restart keeps verification and its batches running.
                current = (await self.api(client, "GET", "/web/verification")).json()
                self.assertEqual(current["state"], "running")
                restored = (await self.api(client, "GET", "/web/verification/accounts")).json()
                self.assertEqual(restored[0]["last_limited_at"], statuses[0]["last_limited_at"])
                async with self.sessions() as db:
                    self.assertEqual(list(await db.scalars(select(GroupSearchRun.status).order_by(GroupSearchRun.id))),
                                     ["running", "running"])
            # The choice may change during an active batch: the removed account stops and its name returns
            # to the queue, but it keeps the name while FloodWait lasts instead of handing it to another account.
            await self.api(client, "PUT", "/web/settings", json={"verification_accounts": [2]})
            await reconcile(self.sessions, web, self.catalog)
            async with self.sessions() as db:
                self.assertEqual(list(await db.scalars(select(GroupSearchRun.status).order_by(GroupSearchRun.id))),
                                 ["stopped", "running"])
            with closing(connect(web)) as local:
                self.assertIsNone(local.execute("SELECT run_id FROM pending WHERE username='group_101'").fetchone()[0])
            await self.api(client, "POST", "/web/verification/stop")
            with closing(connect(web)) as local:
                self.assertEqual(dict(local.execute("SELECT * FROM verification_owner")), {"group_101": 1, "group_102": 2})
                self.assertEqual(local.execute("SELECT count(*) FROM pending WHERE run_id IS NULL").fetchone()[0], 2)
        self.search.assert_not_awaited()

    async def test_verification_concurrency_and_account_reselection(self):
        from parser_web_api import verification_state
        web = self.catalog.with_name("pool_concurrency.db")
        init_web(web)
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend(), fixtures.AsyncClient(transport=fixtures.ASGITransport(app=app),
                                                        base_url="http://test") as client:
            await self.seed()
            async with self.sessions() as db:
                db.add_all(TelegramAccount(id=i, name=f"Fixture {i}", phone=f"{i:06}", status="connected")
                           for i in (2, 3))
                await db.commit()
            await self.api(client, "PUT", "/web/settings", 422, json={"verification_concurrency": 0})
            await self.api(client, "PUT", "/web/settings", json={"verification_accounts": [1, 2, 3],
                                                                 "verification_concurrency": 2})
            verification_state(web, "running")
            with closing(connect(web)) as local, local:
                local.execute("""INSERT INTO request(id,provider,query,at,cycle,status)
                    VALUES(1,'wikimedia','fixture',?,'fixture','ok')""", (now().isoformat(),))
                names = capture(local, 1, [f"https://t.me/group_{i}" for i in range(101, 107)], {})
                local.executemany("INSERT INTO pending(request_id,username) VALUES(1,?)", ((name,) for name in names))
            await reconcile(self.sessions, web, self.catalog, batch_limit=None)
            async with self.sessions() as db:
                runs = list(await db.scalars(select(GroupSearchRun).order_by(GroupSearchRun.id)))
            # Never more batches than the chosen maximum, one account per batch.
            self.assertEqual(len(runs), 2)
            self.assertEqual(len({run.account_id for run in runs}), 2)
            rows = (await self.api(client, "GET", "/web/verification/accounts")).json()
            idle = next(row for row in rows if row["id"] not in {run.account_id for run in runs})
            self.assertTrue(idle["selected"])
            self.assertEqual(idle["idle_reason"], "Досягнуто максимум одночасно активних акаунтів.")
            totals = (await self.api(client, "GET", "/web/verification")).json()["accounts"]
            self.assertEqual((totals["selected"], totals["max_active"]), (3, 2))
            removed = runs[0].account_id
            kept = [account for account in (1, 2, 3) if account != removed]
            # The maximum changes without clearing the queue, and the choice changes during the batch.
            await self.api(client, "PUT", "/web/settings", json={"verification_accounts": kept,
                                                                 "verification_concurrency": 3})
            await reconcile(self.sessions, web, self.catalog, batch_limit=None)
            async with self.sessions() as db:
                self.assertEqual((await db.get(GroupSearchRun, runs[0].id)).status, "stopped")
                active = list(await db.scalars(select(GroupSearchRun).where(GroupSearchRun.status == "running")))
            self.assertTrue(active)
            self.assertNotIn(removed, {run.account_id for run in active})
            self.assertLessEqual(len(active), 2)
            with closing(connect(web)) as local:
                owners = dict(local.execute("SELECT * FROM verification_owner"))
                self.assertNotIn(removed, owners.values())
                # Nothing is lost: every name is either queued or assigned to a chosen account.
                self.assertEqual(local.execute("SELECT count(*) FROM pending").fetchone()[0], len(names))
            # With a preset applied the settings keep the preset's options, the maximum is still saved.
            with closing(connect(web)) as local, local:
                local.execute("UPDATE config SET options=json_set(options,'$.preset_id',99) WHERE id=1")
            await self.api(client, "PUT", "/web/settings", json={"verification_concurrency": 1})
            options = (await self.api(client, "GET", "/web/settings")).json()["options"]
            self.assertEqual((options["verification_concurrency"], options["preset_id"]), (1, 99))
        self.search.assert_not_awaited()

    async def test_web_candidate_controls_preserve_progress_and_respect_floodwait(self):
        web = self.catalog.with_name("verification_web.db")
        init_web(web)
        configure_web({"verification_account": 1, "minutes": 60}, web)
        control_web("paused", web)
        with closing(connect(web)) as db, db:
            db.execute("INSERT INTO request(id,provider,query,at,cycle,status) VALUES(1,'wikimedia','fixture',?,'fixture','ok')",
                       (now().isoformat(),))
            names = capture(db, 1, ["https://t.me/group_101", "https://t.me/group_102", "https://t.me/group_103"], {})
            db.executemany("INSERT INTO pending(request_id,username) VALUES(1,?)", ((name,) for name in names))
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))

        async with self.backend(automation_on=False) as (client, _), fixtures.AsyncClient(
                transport=fixtures.ASGITransport(app=app), base_url="http://test") as web_client:
            await self.seed()
            await self.api(web_client, "POST", "/web/verification/start", 409)
            await client.put("/api/coordinator/automation", json={"enabled": True})
            await self.api(web_client, "POST", "/web/verification/start")
            await reconcile(self.sessions, web, self.catalog)
            run = (await self.api(client, "GET", "/runs")).json()[0]
            await self.api(client, "POST", f"/runs/{run['id']}/pause", 409)

            async def lookup(_phone, *, username, diagnose, **kwargs):
                if username == "group_101":
                    diagnose("open", "telegram_public_text_allowed")
                    return [snapshot(-101, "Група", True)]
                if username == "group_102":
                    diagnose("channel", "telegram_broadcast_channel")
                    return []
                raise DialogSyncError("rate_limit", 60)

            self.search.side_effect = lookup
            await client.post("/api/coordinator/start")
            async with asyncio.timeout(18):
                while not (await client.get("/api/coordinator/status")).json()["paused"]:
                    await asyncio.sleep(.1)
            await reconcile(self.sessions, web, self.catalog)
            data = (await self.api(web_client, "GET", "/web/verification")).json()
            self.assertEqual((data["queued"], data["processed"], data["confirmed"], data["rejected"]), (1, 2, 1, 1))
            self.assertEqual(data["reasons"], {"telegram_broadcast_channel": 1})
            self.assertIsNotNone(data["retry_at"])
            self.assertEqual(data["rate_per_minute"], 0)
            self.assertIsNone(data["eta_seconds"])
            self.assertEqual(verification_stats(web)["rate_per_minute"], .4)
            await self.api(web_client, "POST", "/web/verification/pause")
            await self.api(web_client, "POST", "/web/verification/resume")

            async with web_worker(self.sessions, web, self.catalog):
                state_after_restart = (await self.api(web_client, "GET", "/web/verification")).json()
                self.assertEqual(state_after_restart["state"], "running")
                self.assertEqual(state_after_restart["processed"], 2)
            self.assertEqual(self.search.await_count, 3)

            await self.api(web_client, "POST", "/web/verification/stop")
            await reconcile(self.sessions, web, self.catalog)
            with closing(connect(web)) as db:
                self.assertEqual(tuple(db.execute("SELECT state,run_id FROM config").fetchone()), ("paused", None))
                self.assertEqual(tuple(db.execute("SELECT username,run_id FROM pending").fetchone()), ("group_103", None))
                self.assertEqual(db.execute("SELECT count(*) FROM request").fetchone()[0], 1)

    async def test_bot_quota_uses_actual_my_counters_and_reserves_each_observation_once(self):
        from parser_search_bot import BotProtocolError, my_quota
        from parser_web_api import bot_cursor, record_bot_quota

        web = self.catalog.with_name("bot_quota.db")
        init_web(web)
        token = "bot-quota:1"
        def result(message_id, pages):
            return my_quota(SimpleNamespace(id=message_id, out=False,
                                            raw_text=f"Searches: 1 / 10\nPages Viewed: {pages} / 100"))
        first = result(571, 1)
        next_report = result(584, 5)
        record_bot_quota(web, token, first, ceiling=8, action="next")
        with self.assertRaisesRegex(BotProtocolError, "bot_quota_refresh_required"):
            record_bot_quota(web, token, first, ceiling=8, action="next")
        record_bot_quota(web, token, next_report)
        record_bot_quota(web, token, first)
        init_web(web)
        self.assertEqual(bot_cursor(web, token)["observation"], next_report)
        with self.assertRaisesRegex(BotProtocolError, "bot_quota_exhausted"):
            record_bot_quota(web, token, result(600, 97), ceiling=8, action="next")
        record_bot_quota(web, token, result(601, 0), ceiling=8, action="next")
        self.assertEqual(bot_cursor(web, token)["reserved_after"], 601)

    async def test_bot_schedule_reserves_once_and_honors_pause(self):
        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend(automation_on=False) as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            preset = (await self.api(client, "POST", "/presets", 201, json={
                "name": "Bot schedule", "account_id": 1, "queries": ["astronomy"], "interval_minutes": 60,
            })).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            bot_cursor(web, "bot-dialog:1", {"ready": True})
            instant = now()
            grant = {"evidence": "https://example.test/permission", "actions": 8, "page_cost_ceiling": 8,
                     "valid_until": (instant + timedelta(hours=5)).isoformat()}
            async with self.sessions() as db:
                await set_automation(db, True)
            for _ in range(2):
                await self.api(web_client, "POST", "/web/bot/start", json={"authorized": True, "pages": 1, "schedule": grant})
                result = await self.api(web_client, "GET", "/web/bot")
                self.assertEqual(result.json()["schedule"]["remaining"], 6)
            run_id = result.json()["id"]
            await self.api(web_client, "POST", "/web/bot/pause")
            self.assertFalse((await self.api(web_client, "GET", "/web/bot")).json()["schedule"]["enabled"])
            resumed = await self.api(web_client, "POST", "/web/bot/start", json={"authorized": True, "pages": 1})
            state = (await self.api(web_client, "GET", "/web/bot")).json()
            self.assertEqual(resumed.json()["id"], run_id)
            self.assertEqual((state["state"], state["schedule"]["enabled"], state["schedule"]["remaining"]),
                             ("running", True, 6))
            async with self.sessions() as db:
                await db.execute(update(GroupSearchRun).values(status="completed", finished_at=instant.isoformat()))
                await db.commit()
            with patch("parser_web_api.now", return_value=instant + timedelta(hours=2)):
                await schedule_bot_run(self.sessions, web)
                await schedule_bot_run(self.sessions, web)
                result = await self.api(web_client, "GET", "/web/bot")
                self.assertEqual(result.json()["schedule"]["remaining"], 4)
                async with self.sessions() as db:
                    self.assertEqual(await db.scalar(select(func.count()).select_from(GroupSearchRun)), 2)
                    await GroupDiscovery(None).recover(db)
                    self.assertEqual(await db.scalar(select(GroupSearchRun.status).order_by(GroupSearchRun.id.desc()).limit(1)), "running")
                    await db.execute(update(GroupSearchRun).values(status="completed", finished_at=instant.isoformat()))
                    await db.commit()
                await self.api(web_client, "POST", "/web/bot/pause")
                await schedule_bot_run(self.sessions, web)
                async with self.sessions() as db:
                    self.assertEqual(await db.scalar(select(func.count()).select_from(GroupSearchRun)), 2)

    async def test_presets_and_explicit_schedule(self):
        from group_discovery_models import AUTOMATIC_PRESET, SEARCH_BOT
        from group_discovery_service import SearchOptions, new_run

        async with self.backend() as (client, _):
            await self.seed()
            body = {"name": "Синтетичний пошук", "account_id": 1, "queries": ["пошук"]}
            preset = (await self.api(client, "POST", "/presets", 201, json=body)).json()
            self.assertIsNone(preset["next_at"])
            copy = (await self.api(client, "POST", "/presets", 201, json={**body, "name": "Копія"})).json()
            await self.api(client, "DELETE", f"/presets/{copy['id']}", 204)
            await self.api(client, "PUT", f"/presets/{preset['id']}", json={**body, "interval_minutes": 60})
            async with self.sessions() as db:
                bot = await new_run(db, SearchOptions(account_id=1, queries=["fixture"]))
                bot.status = "paused"
                bot.filters = {**bot.filters, SEARCH_BOT: 10, AUTOMATIC_PRESET: preset["id"]}
                await db.execute(update(GroupSearchPreset).values(next_at=now().isoformat()))
                await db.commit()
            self.search.return_value = []
            await client.post("/api/coordinator/start")
            await self.wait(client, "completed")
            self.assertEqual((await self.api(client, "GET", "/runs")).json()[0]["queries"], ["пошук"])

    async def test_coordinated_preset_persists_unique_keywords_across_accounts(self):
        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend(automation_on=False) as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            async with self.sessions() as db:
                await db.execute(insert(TelegramAccount).values(id=2, name="Second", phone="000002", status="connected"))
                await db.commit()
            await self.api(web_client, "PUT", "/web/settings", json={"verification_accounts": [1, 2]})
            words = ["astronomy", "stars", "planet"]
            preset = (await self.api(client, "POST", "/presets", 201, json={
                "name": "Parallel", "account_id": 1, "queries": words,
            })).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            route = f"/presets/{preset['id']}/run?coordinated=true"
            await self.api(client, "POST", route, 201)
            await self.api(client, "POST", route, 201)
            runs = (await self.api(client, "GET", f"/runs?preset_id={preset['id']}&active_only=true")).json()
            self.assertEqual(len(runs), 2)
            self.assertEqual({run["account_id"] for run in runs}, {1, 2})
            self.assertCountEqual([word for run in runs for word in run["queries"]], words)
            summary = (await self.api(client, "GET", f"/presets/{preset['id']}/search-summary")).json()
            self.assertEqual((summary["completed"], summary["total"], len(summary["batches"])), (0, 3, 2))
            self.assertEqual(summary["queued"], 0)
            for period in ("today", "24h", "all"):
                totals = (await self.api(web_client, "GET", f"/web/verification?period={period}")).json()
                accounts = (await self.api(web_client, "GET", f"/web/verification/accounts?period={period}")).json()
                self.assertEqual(totals["accounts"]["connected"], 2)
                self.assertEqual(sum(row["assigned"] for row in accounts), len(words))
            self.search.assert_not_awaited()

    async def test_native_summary_and_queue_use_distinct_groups_and_real_admission(self):
        from group_discovery_service import GroupDiscovery
        from parser_web_api import verification_state
        from group_discovery_models import WEB_VERIFICATION

        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            preset = (await self.api(client, "POST", "/presets", 201, json={
                "name": "Native handoff", "account_id": 1, "queries": ["astronomy"],
                "target": {"keywords": ["astronomy"], "languages": ["en"]},
            })).json()
            uri = f"/presets/{preset['id']}"
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            result = (await self.api(client, "POST", uri + "/run?coordinated=true", 201)).json()
            async with self.sessions() as db:
                run = await db.get(GroupSearchRun, result["id"])
                stamp = now().isoformat()
                run.status, run.position, run.finished_at = "completed", 1, stamp
                run.counters = {**run.counters, "duplicates": 1, "group_observations": {"-101": 2, "-102": 1, "-103": 1}}
                for identity, name, title, language in (
                    (-101, "target_group", "Astronomy group", "en"),
                    (-102, "missing_group", "Astronomy group", None),
                    (-103, "other_group", "Other group", "en"),
                ):
                    db.add(DiscoveredGroup(id=identity, username=name, title=title, search_title=title.lower(),
                                           kind="supergroup", status="review", language=language, members=50,
                                           first_seen_at=stamp, checked_at=stamp,
                                           metadata_json={"checked_account_id": 1, "public_access": True}))
                await db.commit()
            with closing(connect(web)) as local, local:
                req = local.execute("""INSERT INTO request(provider,query,at,cycle,status)
                    VALUES('wikimedia','astronomy',?,'fixture','ok')""", (stamp,)).lastrowid
                capture(local, req, ["https://t.me/target_group"], {})
                local.execute("INSERT INTO pending(request_id,username) VALUES(?,'target_group')", (req,))
            await reconcile(self.sessions, web, self.catalog)
            await reconcile(self.sessions, web, self.catalog)
            summary = (await self.api(client, "GET", uri + "/search-summary")).json()
            self.assertEqual([summary[key] for key in ("unique", "duplicates", "targets", "rejected", "queued")],
                             [3, 1, 1, 1, 1])
            dump = await self.api(client, "POST", uri + "/usernames", json={"scope": "preset"})
            self.assertEqual(dump.content, b"@target_group\n")
            with closing(connect(web)) as local:
                self.assertEqual([row[0] for row in local.execute("SELECT username FROM pending")], ["missing_group"])
            stats = (await self.api(web_client, "GET", "/web/verification")).json()
            self.assertEqual((stats["found"], stats["processed"], stats["eligible_queued"]), (3, 2, 1))
            verification_state(web, "running")
            await reconcile(self.sessions, web, self.catalog)
            async with self.sessions() as db:
                batches = [run for run in await db.scalars(select(GroupSearchRun)) if run.filters.get(WEB_VERIFICATION)]
                self.assertEqual([run.queries for run in batches], [["@missing_group"]])
                queued_id = batches[0].id
                group = await db.get(DiscoveredGroup, -102)
                group.language = "en"
                await db.commit()
            coordinator = fixtures.main.account_coordinator
            discovery = GroupDiscovery(coordinator)
            settings = coordinator.get_settings()
            async with self.sessions() as db:
                await discovery.prepare(db, settings, 1)
                task = await coordinator.claim_task(db, ("group_search",), settings=settings)
                await discovery.search_task(db, task)
                queued = await db.get(GroupSearchRun, queued_id)
                self.assertEqual(queued.counters["candidate_outcomes"]["0"]["reason"], "recent_telegram_verification")
            await reconcile(self.sessions, web, self.catalog)
            with closing(connect(web)) as local:
                self.assertEqual(local.execute("SELECT count(*) FROM pending").fetchone()[0], 0)
            summary = (await self.api(client, "GET", uri + "/search-summary")).json()
            self.assertEqual(summary["queued"], 1)
            self.search.assert_not_awaited()

    async def test_coordinated_preset_interleaves_native_and_verification(self):
        from group_discovery_service import SearchOptions, new_run

        web = self.db_path.with_name("web_search.db")
        app = FastAPI()
        app.include_router(web_router(web, self.sessions))
        async with self.backend() as (client, _), fixtures.AsyncClient(
            transport=fixtures.ASGITransport(app=app), base_url="http://test",
        ) as web_client:
            await self.seed()
            async with self.sessions() as db:
                await db.execute(insert(TelegramAccount).values(id=2, name="Paused", phone="000002", status="connected"))
                manual = await new_run(db, SearchOptions(account_id=2, queries=["paused keyword"]))
                manual.status = "paused"
                await db.commit()
            await self.api(web_client, "PUT", "/web/settings", json={"verification_accounts": [2, 1]})
            body = {"name": "Coordinated", "account_id": 1, "queries": ["astronomy"],
                    "target": {"keywords": ["astronomy", "orbit", "planets"]}}
            preset = (await self.api(client, "POST", "/presets", 201, json=body)).json()
            await self.api(web_client, "POST", f"/web/preset/{preset['id']}")
            import_rows(self.catalog, [{"type": "group", "username": "astronomy_fixture",
                                        "title": "Astronomy group"}], source_details("tgsonar"))
            native = (await self.api(client, "POST", f"/presets/{preset['id']}/run?coordinated=true", 201)).json()
            self.assertEqual(native["account_id"], 1)
            async with self.sessions() as db:
                db.add(CoordinatorControl(id=1, pause_reason="rate_limit", paused_until=(now() - timedelta(seconds=1)).replace(tzinfo=None)))
                await db.commit()
            self.assertFalse((await client.get("/api/coordinator/status")).json()["paused"])
            self.assertEqual((await self.api(client, "POST", f"/presets/{preset['id']}/run?coordinated=true", 201)).json()["id"],
                             native["id"])
            await self.api(web_client, "POST", "/web/verification/start")
            await reconcile(self.sessions, web, self.catalog)
            async def lookup(_phone, *, username, **kwargs):
                if not username:
                    return []
                kwargs["diagnose"]("open", "telegram_public_text_allowed")
                return [{**snapshot(-999, "Astronomy group", True), "username": username}]

            self.search.side_effect = lookup
            await client.post("/api/coordinator/start")
            async with asyncio.timeout(25):
                while self.search.await_count < 4:
                    await asyncio.sleep(.1)
            calls = [call.kwargs["username"] for call in self.search.await_args_list]
            self.assertIn("astronomy_fixture", calls[:3])
            self.assertEqual((await self.api(client, "GET", f"/runs?preset_id={preset['id']}")).json()[0]["id"], native["id"])

    async def test_pause_interrupts_active_query_without_committing_partial_results(self):
        async with self.backend() as (client, _):
            await self.seed()
            entered = asyncio.Event()
            release = asyncio.Event()
            interrupted = asyncio.Event()

            async def interruptible(*args, can_continue, **kwargs):
                entered.set()
                await release.wait()
                if not await can_continue():
                    interrupted.set()
                    raise GroupSearchInterrupted
                return [snapshot(-101, "Відкрита група", True)]

            self.search.side_effect = interruptible
            run = (await self.api(client, "POST", "/runs", 201, json={"account_id": 1, "queries": ["пошук"]})).json()
            await client.post("/api/coordinator/start")
            try:
                await asyncio.wait_for(entered.wait(), 10)
                await self.api(client, "POST", f"/runs/{run['id']}/pause")
            finally:
                release.set()
            await asyncio.wait_for(interrupted.wait(), 5)
            state = await self.wait(client, "paused")
            self.assertEqual(state["position"], 0)
            self.assertEqual((await self.api(client, "GET", "/groups")).json()["total"], 0)
            await self.api(client, "POST", f"/runs/{run['id']}/resume")
            state = await self.wait(client, "completed")
            self.assertEqual(state["position"], 1)

    async def test_database_page_at_1000_to_50000_groups(self):
        async with self.backend(automation_on=False) as (client, _):
            previous = 0
            for size in (1000, 5000, 10000, 50000):
                start = perf_counter()
                instant = now().isoformat()
                async with self.sessions() as db:
                    for first in range(previous + 1, size + 1, 500):
                        rows = []
                        for index in range(first, min(first + 500, size + 1)):
                            item = snapshot(-index, f"Синтетична група {index}", True)
                            rows.append(dict(id=-index, title=item["title"], search_title=normalized(item["title"]),
                                             username=item["username"], description=item["description"], kind=item["kind"],
                                             status="open", members=50, metadata_json=item, first_seen_at=instant, checked_at=instant))
                        await db.execute(insert(DiscoveredGroup), rows)
                    await db.commit()
                insert_ms = (perf_counter() - start) * 1000
                start = perf_counter()
                page = (await self.api(client, "GET", f"/groups?offset={size - 25}&limit=25")).json()
                page_ms = (perf_counter() - start) * 1000
                self.assertEqual((page["total"], len(page["items"])), (size, 25))
                print(f"Groups {size}: inserted {size - previous} in {insert_ms:.1f} ms; last page in {page_ms:.1f} ms", flush=True)
                previous = size


class MetadataTests(unittest.TestCase):
    def test_ordinary_members_and_admin_rights_are_independent(self):
        entity = Channel(id=123, title="Synthetic", photo=None, date=now(), megagroup=True, creator=True,
                         username="synthetic", default_banned_rights=ChatBannedRights(until_date=None, send_plain=True))
        result = channel_snapshot(entity, SimpleNamespace(about="Public description", participants_count=50, slowmode_seconds=15))
        self.assertEqual(result["status"], "closed")
        self.assertFalse(result["rights"]["text"])
        self.assertTrue(result["account_rights"]["text"])
        self.assertIsNone(result["advertising_allowed"])
        entity.default_banned_rights = None
        self.assertEqual(channel_snapshot(entity)["status"], "review")


class TelegramAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_measured_query_and_filter_reuse_my_across_confirmed_dialog_results(self):
        from parser_web_api import authorize_bot_action, confirm_bot_quota_sample, record_bot_quota
        from parser_search_bot import BotProtocolError, signature

        def quota(number, searches, pages):
            return {"message_id": number, "searches": [searches, 10], "pages_viewed": [pages, 100]}

        with TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            init_web(path)
            token = "bot-quota:9"
            samples = [
                (quota(40, 3, 12), "query", "query"),
                (quota(42, 4, 12), "filter", "inline_filter"),
                (quota(44, 4, 13), "query", "query"),
                (quota(46, 5, 13), "filter", "inline_filter"),
            ]
            for observation, action, operation in samples:
                record_bot_quota(path, token, observation, action=action, live_page_balance=True,
                                 operation=operation, checkpoint=("word", {}))
                confirm_bot_quota_sample(path, token, "word")
            latest_my = quota(48, 5, 14)
            record_bot_quota(path, token, latest_my)
            self.assertEqual(bot_cursor(path, token)["observed_costs"], {
                "query": {"cost": [1, 0], "count": 2}, "inline_filter": {"cost": [0, 1], "count": 2},
            })
            client = AsyncMock()
            client.get_messages.return_value = [SimpleNamespace(
                id=48, out=False, raw_text="Searches: 5/10\nPages Viewed: 14/100")]
            observation, options = await authorize_bot_action(
                client, "bot", "query", path, token, None,
                native_action=True, defer_reservation=True, quota_operation="query",
            )
            record_bot_quota(path, token, observation, checkpoint=("next-word", {}), **options)
            reply = SimpleNamespace(id=50, out=False, raw_text="Choose groups", buttons=[])
            confirm_bot_quota_sample(path, token, "next-word", {"message": 50, "signature": signature(reply)})
            client.get_messages.return_value = [reply]
            await authorize_bot_action(client, "bot", "filter", path, token, None,
                                       native_action=True, quota_operation="inline_filter")
            self.assertEqual(bot_cursor(path, token)["local_spend"], [1, 1])
            self.assertEqual(bot_cursor(path, token)["observation"], latest_my)
            client.send_message.assert_not_awaited()
            client.get_messages.return_value = [SimpleNamespace(id=51, out=True, raw_text="Other request")]
            with self.assertRaisesRegex(BotProtocolError, "bot_quota_refresh_required"):
                await authorize_bot_action(client, "bot", "query", path, token, None,
                                           native_action=True, quota_operation="query")

    async def test_uncommitted_action_reuses_my_and_only_one_writer_can_refresh(self):
        from parser_web_api import authorize_bot_action, record_bot_quota, reserve_quota_refresh
        from parser_search_bot import my_quota

        with TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            init_web(path)
            token = "bot-quota:1"
            result = SimpleNamespace(id=42, out=False, raw_text="Searches: 1/10\nPages Viewed: 5/100")
            client = AsyncMock()
            client.get_messages.return_value = [result]
            plans = [await authorize_bot_action(client, "bot", "query", path, token, None,
                                                native_action=True, defer_reservation=True) for _ in range(2)]
            self.assertEqual(plans[0], plans[1])
            self.assertNotIn("reserved_after", bot_cursor(path, token))
            observation, options = plans[0]
            record_bot_quota(path, token, observation, checkpoint=("query-checkpoint", {"inflight": True}), **options)
            self.assertEqual(bot_cursor(path, token)["reserved_after"], 42)
            self.assertTrue(bot_cursor(path, "query-checkpoint")["inflight"])
            races = await asyncio.gather(*(asyncio.to_thread(reserve_quota_refresh, path, token, 42) for _ in range(2)))
            self.assertCountEqual(races, [True, False])
            result.id = 44
            record_bot_quota(path, token, my_quota(result))
            self.assertFalse(reserve_quota_refresh(path, token, 42))
            client.send_message.assert_not_awaited()

            other = AsyncMock()
            sent_my = SimpleNamespace(id=45, out=True, raw_text="👤My")
            fresh_reply = SimpleNamespace(id=46, out=False, raw_text="Searches: 1/10\nPages Viewed: 5/100")
            other.get_messages.side_effect = [[sent_my], [fresh_reply, sent_my]]
            await authorize_bot_action(other, "bot", "query", path, token, None,
                                       can_continue=AsyncMock(return_value=True), native_action=True)
            self.assertEqual(bot_cursor(path, token)["reserved_after"], 46)
            other.send_message.assert_not_awaited()

    def test_inline_page_cost_is_observed_and_disagreement_disables_reuse(self):
        from parser_search_bot import BotProtocolError
        from parser_web_api import confirm_bot_quota_sample, record_bot_quota

        def quota(message, pages):
            return {"message_id": message, "searches": [1, 10], "pages_viewed": [pages, 100]}

        with TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            init_web(path)
            token = "bot-quota:1"
            params = {"action": "next", "live_page_balance": True, "operation": "inline_next"}
            for message, pages in ((50, 90), (52, 92)):
                record_bot_quota(path, token, quota(message, pages), checkpoint=("page", {}), **params)
                confirm_bot_quota_sample(path, token, "page")
            current = quota(54, 94)
            record_bot_quota(path, token, current, checkpoint=("page", {}), **params)
            record_bot_quota(path, token, current, checkpoint=("page", {}), **params)
            self.assertEqual(bot_cursor(path, token)["local_spend"], [0, 4])
            with self.assertRaisesRegex(BotProtocolError, "bot_quota_refresh_required"):
                record_bot_quota(path, token, current, **params)
            changed = quota(56, 99)
            record_bot_quota(path, token, changed, **params)
            self.assertTrue(bot_cursor(path, token)["local_cost_conflict"])
            with self.assertRaisesRegex(BotProtocolError, "bot_quota_refresh_required"):
                record_bot_quota(path, token, changed, **params)

    async def test_reply_keyboard_persists_across_history_pages_and_restart(self):
        from parser_web_api import authorize_bot_action
        from telethon.tl.types import ButtonTypeDefault, ReplyKeyboardMarkup

        def menu(number, label):
            return SimpleNamespace(id=number, out=False, raw_text="Menu", reply_markup=ReplyKeyboardMarkup([
                KeyboardButtonRow([KeyboardButton(label, ButtonTypeDefault())]),
            ]))

        def messages(high, low):
            return [SimpleNamespace(id=number, out=False, raw_text="Advertisement", buttons=[])
                    for number in range(high, low - 1, -1)]

        def quota(number):
            return SimpleNamespace(id=number, out=False, date=now(),
                                   raw_text="Searches: 1/10\nPages Viewed: 5/100")

        with TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            init_web(path)
            token = "bot-quota:1"
            allowed = AsyncMock(return_value=True)
            first = AsyncMock()
            first.get_messages.side_effect = [[quota(220)], messages(220, 121), [menu(20, "👤My")], [quota(222)]]
            bot_cursor(path, token, {"reserved_after": 220})
            await authorize_bot_action(first, "bot", "query", path, token, None,
                                       can_continue=allowed, native_action=True)
            self.assertEqual(first.get_messages.await_args_list[2].kwargs["offset_id"], 121)
            self.assertEqual(bot_cursor(path, token)["keyboard"], {"through": 220, "message_id": 20, "my": "👤My"})
            init_web(path)
            restarted = AsyncMock()
            restarted.get_messages.side_effect = [[quota(350)], messages(350, 251),
                                                   [*messages(250, 241), menu(240, "👤 My")], [quota(352)]]
            saved = bot_cursor(path, token)
            bot_cursor(path, token, {**saved, "reserved_after": 350})
            await authorize_bot_action(restarted, "bot", "query", path, token, None,
                                       can_continue=allowed, native_action=True)
            restarted.send_message.assert_awaited_once_with("bot", "👤 My", parse_mode=None)
            self.assertEqual(bot_cursor(path, token)["keyboard"]["message_id"], 240)
            later = AsyncMock()
            later.get_messages.side_effect = [[quota(352)], messages(370, 340), menu(240, "👤 My"), [quota(372)]]
            await authorize_bot_action(later, "bot", "next", path, token, None,
                                       can_continue=allowed, native_action=True)
            self.assertEqual(later.get_messages.await_args_list[2].kwargs["ids"], 240)
            later.send_message.assert_awaited_once_with("bot", "👤 My", parse_mode=None)

    async def test_hidden_keyboard_restores_menu_only_before_new_query(self):
        from parser_web_api import authorize_bot_action, reserve_quota_refresh
        from parser_search_bot import BotProtocolError
        from telethon.tl.types import ButtonTypeDefault, ReplyKeyboardHide, ReplyKeyboardMarkup

        hidden = SimpleNamespace(id=40, out=False, raw_text="Menu hidden", reply_markup=ReplyKeyboardHide())
        menu = SimpleNamespace(id=42, out=False, raw_text="Menu", reply_markup=ReplyKeyboardMarkup([
            KeyboardButtonRow([KeyboardButton("👤My", ButtonTypeDefault())]),
        ]))
        quota = SimpleNamespace(id=44, out=False, date=now(),
                                raw_text="Searches: 1/10\nPages Viewed: 5/100")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            init_web(path)
            token = "bot-quota:1"
            client = AsyncMock()
            allowed = AsyncMock(return_value=True)
            client.get_messages.side_effect = [[hidden], [hidden]]
            with self.assertRaisesRegex(BotProtocolError, "bot_quota_keyboard_missing"):
                await authorize_bot_action(client, "bot", "next", path, token, None,
                                           can_continue=allowed, native_action=True)
            client.send_message.assert_not_awaited()
            client.get_messages.side_effect = [[hidden], [hidden], hidden, [menu], [quota]]
            await authorize_bot_action(client, "bot", "query", path, token, None,
                                       can_continue=allowed, native_action=True)
            self.assertEqual([call.args[1] for call in client.send_message.await_args_list], ["/start", "👤My"])
            self.assertNotIn("menu_after", bot_cursor(path, token))
            self.assertTrue(reserve_quota_refresh(path, token, 46, field="menu_after"))
            init_web(path)
            restored_menu = SimpleNamespace(**{**vars(menu), "id": 48})
            later_quota = SimpleNamespace(**{**vars(quota), "id": 50})
            restarted = AsyncMock()
            restarted.get_messages.side_effect = [[restored_menu], [restored_menu], [restored_menu], [later_quota]]
            await authorize_bot_action(restarted, "bot", "query", path, token, None,
                                       can_continue=allowed, native_action=True)
            restarted.send_message.assert_awaited_once_with("bot", "👤My", parse_mode=None)
            self.assertNotIn("menu_after", bot_cursor(path, token))

    async def test_reply_keyboard_survives_more_than_ten_inline_responses(self):
        from parser_search_bot import KEYBOARD_LOOKBACK, refresh_quota
        from telethon.tl.types import ButtonTypeDefault, ReplyKeyboardHide, ReplyKeyboardMarkup

        keyboard = SimpleNamespace(id=20, out=False, raw_text="Menu",
                                   reply_markup=ReplyKeyboardMarkup([KeyboardButtonRow([
                                       KeyboardButton("👤My", ButtonTypeDefault()),
                                   ])]))
        messages = [SimpleNamespace(id=number, out=False, raw_text="Advertisement", buttons=[])
                    for number in range(34, 20, -1)]
        quota = SimpleNamespace(id=36, out=False, date=now(),
                                raw_text="Searches: 0/10\nPages Viewed: 4/100")
        client = AsyncMock()
        client.get_messages.side_effect = [[*messages, keyboard], [quota]]
        result = await refresh_quota(client, "bot", AsyncMock(return_value=True), AsyncMock(return_value=True))
        self.assertEqual(result["pages_viewed"], [4, 100])
        self.assertEqual(client.get_messages.await_args_list[0].kwargs["limit"], KEYBOARD_LOOKBACK)
        client.send_message.assert_awaited_once_with("bot", "👤My", parse_mode=None)
        client.reset_mock()
        hide = SimpleNamespace(id=35, out=False, raw_text="", reply_markup=ReplyKeyboardHide())
        client.get_messages.side_effect = [[hide, *messages, keyboard]]
        from parser_search_bot import BotProtocolError
        with self.assertRaisesRegex(BotProtocolError, "bot_quota_keyboard_missing"):
            await refresh_quota(client, "bot", AsyncMock(return_value=True), AsyncMock(return_value=True))
        client.send_message.assert_not_awaited()

    async def test_start_initializes_from_reply_keyboard_and_is_not_repeated(self):
        from parser_search_bot import prepare_dialog
        from telethon.tl.types import ButtonTypeDefault, ReplyKeyboardMarkup

        menu = SimpleNamespace(id=12, out=False, raw_text="Menu",
                               reply_markup=ReplyKeyboardMarkup([KeyboardButtonRow([
                                   KeyboardButton("👤My", ButtonTypeDefault()),
                               ])]))
        client = AsyncMock()
        client.get_messages.side_effect = [[], [menu], [menu]]
        save, allowed, authorize = AsyncMock(), AsyncMock(return_value=True), AsyncMock()
        with patch("parser_search_bot.ACTION_DELAY", 0):
            await prepare_dialog(client, "bot", {}, save, allowed, permitted=True, authorize_action=authorize)
            await prepare_dialog(client, "bot", {"start_reserved": True}, save, allowed, permitted=True,
                                 authorize_action=authorize)
        client.send_message.assert_awaited_once_with("bot", "/start", parse_mode=None)
        authorize.assert_awaited_once_with(client, "bot", "start")
        self.assertEqual(save.await_args.args[0], {"ready": True})

    async def test_native_pagination_refreshes_my_with_saved_confirmation_only(self):
        from parser_web_api import authorize_bot_action, native_bot_action_allowed
        from telethon.tl.types import ButtonTypeDefault, ReplyKeyboardMarkup

        with TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            init_web(path)
            keyboard = ReplyKeyboardMarkup([KeyboardButtonRow([KeyboardButton("👤My", ButtonTypeDefault())])])
            page = SimpleNamespace(id=40, out=False, raw_text="Groups", reply_markup=keyboard)
            report = SimpleNamespace(id=42, out=False, date=now(),
                                     raw_text="Searches: 0/10\nPages Viewed: 1/100")
            client = AsyncMock()
            client.get_messages.side_effect = [[page], [page], [report]]
            settings = {"user_confirmed": True}
            await authorize_bot_action(client, "bot", "next", path, "bot-quota:1", None,
                                       can_continue=AsyncMock(return_value=True),
                                       native_action=native_bot_action_allowed(settings, "next"))
            client.send_message.assert_awaited_once_with("bot", "👤My", parse_mode=None)
            self.assertEqual(bot_cursor(path, "bot-quota:1")["reserved_after"], 42)
            self.assertTrue(native_bot_action_allowed(settings, "query"))
            self.assertFalse(native_bot_action_allowed({}, "next"))

    async def test_pagination_uses_observed_balance_without_a_per_click_ceiling(self):
        from parser_web_api import authorize_bot_action, documented_action
        from parser_search_bot import BotProtocolError

        with TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            init_web(path)
            client = AsyncMock()
            client.get_messages.return_value = [SimpleNamespace(
                id=51, out=False, date=now(), raw_text="Searches: 12/12\nPages Viewed: 149/150")]
            grant = {"evidence": "https://example.test/permission", "page_cost": {}, "search_cost": {}}
            self.assertTrue(documented_action(grant, "next"))
            self.assertFalse(documented_action(grant, "query"))
            with self.assertRaisesRegex(BotProtocolError, "bot_action_permission_required"):
                await authorize_bot_action(client, "bot", "next", path, "bot-quota:1", None)
            await authorize_bot_action(client, "bot", "next", path, "bot-quota:1", grant)
            with self.assertRaisesRegex(BotProtocolError, "bot_quota_refresh_required"):
                await authorize_bot_action(client, "bot", "next", path, "bot-quota:1", grant)
            client.get_messages.return_value = [SimpleNamespace(
                id=52, out=False, date=now(), raw_text="Searches: 12/12\nPages Viewed: 150/150")]
            with self.assertRaisesRegex(BotProtocolError, "bot_quota_exhausted"):
                await authorize_bot_action(client, "bot", "next", path, "bot-quota:1", grant)
            client.send_message.assert_not_awaited()

    async def test_inline_callback_timeout_reads_new_page_without_repeating_click(self):
        from telethon.errors import BotResponseTimeoutError
        from telethon.tl.functions.messages import GetBotCallbackAnswerRequest
        from parser_search_bot import is_service_command, search_page, signature

        markup = ReplyInlineMarkup([KeyboardButtonRow([
            KeyboardButton("➡️", InlineButtonTypeCallback(b"next")),
        ])])
        first = SimpleNamespace(id=40, out=False, raw_text="Groups\n@first_group\nPage 4/5",
                                reply_markup=markup, get_entities_text=lambda _: [])
        my = SimpleNamespace(id=41, out=True, raw_text="👤\u200b\u00a0 My")
        second = SimpleNamespace(id=42, out=False, raw_text="Groups\n@second_group\nPage 5/5",
                                 buttons=[], get_entities_text=lambda _: [])
        fake = AsyncMock()
        fake.is_user_authorized.return_value = True
        fake.get_input_entity.return_value = "bot"
        fake.get_messages.side_effect = [first, [my], [first, my, second]]
        fake.side_effect = BotResponseTimeoutError(request=None)
        cursor = {"phase": "groups", "message": 40, "pages": 4, "page": 4,
                  "total_pages": 5, "signature": signature(first)}
        reserve = AsyncMock()
        authorize = AsyncMock()
        with patch("parser_search_bot.TelegramClient", return_value=fake), patch("parser_search_bot.ACTION_DELAY", 0):
            links, page = await search_page("000911", "fixture", cursor, reserve, AsyncMock(return_value=True),
                                            authorize_action=authorize)
        self.assertTrue(is_service_command("👤My"))
        self.assertFalse(is_service_command("my search"))
        self.assertEqual((page["page"], page["done"], links[0]["url"]), (5, True, "https://t.me/second_group"))
        fake.assert_awaited_once()
        request = fake.await_args.args[0]
        self.assertIsInstance(request, GetBotCallbackAnswerRequest)
        self.assertEqual((request.peer, request.msg_id, request.data), ("bot", 40, b"next"))
        authorize.assert_awaited_once_with(fake, "bot", "next", quota_operation="inline_next")
        self.assertEqual(reserve.await_args.args[0]["pending"]["threshold"], 40)
        fake.send_message.assert_not_awaited()

    async def test_pending_query_waits_for_group_filter_to_appear(self):
        from parser_search_bot import search_page
        from telethon.tl.types import InlineButtonTypeCallback, ReplyInlineMarkup

        outgoing = SimpleNamespace(id=20, out=True, raw_text="fixture")
        incomplete = SimpleNamespace(id=21, out=False, raw_text="Page 1/2", buttons=[],
                                     get_entities_text=lambda _: [])
        ready = SimpleNamespace(**{**vars(incomplete), "reply_markup": ReplyInlineMarkup([
            KeyboardButtonRow([KeyboardButton("Groups", InlineButtonTypeCallback(b"groups"))]),
        ])})
        fake = AsyncMock()
        fake.is_user_authorized.return_value = True
        fake.get_messages.side_effect = [[outgoing, incomplete], [outgoing, ready]]
        cursor = {"inflight": True, "pending": {"action": "query", "threshold": 20}}
        with patch("parser_search_bot.TelegramClient", return_value=fake), patch(
                "parser_search_bot.REPLY_POLL_INTERVAL", 0):
            links, page = await search_page("000911", "fixture", cursor, AsyncMock(), AsyncMock(return_value=True))
        self.assertEqual((links, page["phase"], page["message"]), ([], "filter", 21))
        fake.send_message.assert_not_awaited()

    def test_explicit_action_budget_uses_observed_quota_limits(self):
        from parser_web_api import record_bot_quota

        with TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            init_web(path)
            observation = {"message_id": 42, "searches": [11, 12], "pages_viewed": [149, 150]}
            record_bot_quota(path, "bot-quota:1", observation, ceiling=1, action="query", search_ceiling=1)
            self.assertEqual(bot_cursor(path, "bot-quota:1")["reserved_after"], 42)

    async def test_reply_keyboard_next_can_resume_without_repeating_the_button_text(self):
        from parser_search_bot import search_page, signature
        from telethon.tl.types import ButtonTypeDefault, ReplyKeyboardMarkup

        markup = ReplyKeyboardMarkup([KeyboardButtonRow([KeyboardButton("➡️", ButtonTypeDefault())])])
        first = SimpleNamespace(id=31, out=False, raw_text="Groups\n👥 @first_group\nPage 1/2",
                                reply_markup=markup, get_entities_text=lambda _: [])
        outgoing = SimpleNamespace(id=32, out=True, raw_text="➡️")
        second = SimpleNamespace(id=33, out=False, raw_text="Groups\n👥 @second_group\nPage 2/2",
                                 buttons=[], get_entities_text=lambda _: [])
        fake = AsyncMock()
        fake.is_user_authorized.return_value = True
        fake.send_message.return_value = outgoing
        fake.get_messages.side_effect = [first, [], [first], [outgoing, second]]
        cursor = {"phase": "groups", "message": 31, "pages": 1, "page": 1, "total_pages": 2,
                  "signature": signature(first)}
        reserve = AsyncMock()
        with patch("parser_search_bot.TelegramClient", return_value=fake), patch("parser_search_bot.ACTION_DELAY", 0):
            links, page = await search_page("000911", "fixture", cursor, reserve, AsyncMock(return_value=True))
            self.assertEqual((page["page"], page["done"], links[0]["url"]), (2, True, "https://t.me/second_group"))
            self.assertEqual(fake.send_message.await_args.args[1], "➡️")
            pending = reserve.await_args_list[0].args[0]
            fake.reset_mock()
            fake.get_messages.side_effect = [[outgoing, second]]
            _, page = await search_page("000911", "fixture", pending, reserve, AsyncMock(return_value=True))
            self.assertEqual(page["page"], 2)
            fake.send_message.assert_not_awaited()
    async def test_documented_my_refresh_reserves_and_never_reposts_pending_command(self):
        from parser_web_api import authorize_bot_action, reserve_quota_refresh
        from telethon.tl.types import ButtonTypeDefault, ReplyKeyboardMarkup

        with TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            init_web(path)
            quota_key = "bot-quota:1"
            keyboard = ReplyKeyboardMarkup([KeyboardButtonRow([KeyboardButton("👤 My", ButtonTypeDefault())])])
            result = SimpleNamespace(id=40, out=False, raw_text="Groups", reply_markup=keyboard)
            observation = SimpleNamespace(id=42, out=False, date=now(),
                                          raw_text="Daily Searches: 1/10\nPages Viewed: 6/100\nSubscription: Free")
            client = AsyncMock()
            client.get_messages.side_effect = [[result], [result], [observation]]
            grant = {"page_cost": {"next": 1}, "search_cost": {"next": 0}, "free_quota_refresh": True}
            await authorize_bot_action(client, "bot", "next", path, quota_key, grant,
                                       can_continue=AsyncMock(return_value=True))
            client.send_message.assert_awaited_once_with("bot", "👤 My", parse_mode=None)
            self.assertEqual(bot_cursor(path, quota_key)["observation"]["subscription"], "Free")
            self.assertTrue(reserve_quota_refresh(path, quota_key, 50))
            self.assertFalse(reserve_quota_refresh(path, quota_key, 51))
            client.reset_mock()
            fresh = SimpleNamespace(id=52, out=False, raw_text="Searches: 1/10\nPages Viewed: 7/100")
            client.get_messages.side_effect = [[result], [result], [fresh]]
            await authorize_bot_action(client, "bot", "next", path, quota_key, grant,
                                       can_continue=AsyncMock(return_value=True))
            client.send_message.assert_not_awaited()
            self.assertNotIn("refresh_after", bot_cursor(path, quota_key))

    async def test_documented_zero_cost_filter_does_not_send_my(self):
        from parser_web_api import authorize_bot_action

        with TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            init_web(path)
            client = AsyncMock()
            client.get_messages.return_value = []
            grant = {"page_cost": {"filter": 0}, "search_cost": {"filter": 0}, "free_quota_refresh": True}
            await authorize_bot_action(client, "bot", "filter", path, "bot-quota:1", grant,
                                       can_continue=AsyncMock(return_value=True))
            client.send_message.assert_not_awaited()
    async def test_independent_modules_share_the_session_lock(self):
        from telegram_service import guarded_telegram_read, serialized_telegram_session

        entered, release, write_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        @guarded_telegram_read
        async def read(_phone):
            entered.set()
            await release.wait()

        @serialized_telegram_session
        async def write(_phone):
            write_entered.set()

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(read("123456"))
            await entered.wait()
            tasks.create_task(write("+123456"))
            await asyncio.sleep(0)
            self.assertFalse(write_entered.is_set())
            release.set()
        self.assertTrue(write_entered.is_set())

    async def test_bot_recovers_reserved_query_from_sqlite_without_sending(self):
        from parser_search_bot import BotProtocolError, CHANNEL_BUTTONS, GROUP_BUTTONS, callback, emoji_labels, page_numbers, search_page
        from parser_web_api import bot_cursor

        group = KeyboardButton("👥︎", InlineButtonTypeCallback(b"fixture"))
        channel = KeyboardButton("📣️", InlineButtonTypeCallback(b"channel-fixture"))
        menu = SimpleNamespace(id=42, out=False, raw_text="Page 1/2227\nSort by relevance and activity",
                               reply_markup=ReplyInlineMarkup([KeyboardButtonRow([group, channel])]), buttons=None)
        query = SimpleNamespace(id=41, out=True, raw_text="fixture")
        fake = AsyncMock()
        fake.is_user_authorized.return_value = True
        fake.get_messages.return_value = [menu, query]
        self.assertIs(callback(menu, CHANNEL_BUTTONS), channel)
        self.assertEqual(page_numbers(menu), (1, 2227))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "web.db"
            init_web(path)

            async def reserve(state):
                bot_cursor(path, "fixture", state)

            await reserve({"inflight": True, "pending": {"action": "query", "after": 40}})
            checkpoint = await asyncio.to_thread(
                subprocess.check_output, [sys.executable, "-c",
                    "import json,sys; from pathlib import Path; from parser_web_api import bot_cursor; "
                    "print(json.dumps(bot_cursor(Path(sys.argv[1]), 'fixture')))", str(path)],
                text=True, timeout=30, cwd=Path(__file__).parent,
            )
            with patch("parser_search_bot.TelegramClient", return_value=fake):
                _, result = await search_page("000971", "fixture", json.loads(checkpoint), reserve,
                                              AsyncMock(return_value=True))
                self.assertEqual((result["phase"], result["message"]), ("filter", 42))
                self.assertEqual(bot_cursor(path, "fixture")["pending"]["threshold"], 41)
                fake.get_messages.return_value.insert(0, SimpleNamespace(id=43, out=True, raw_text="other"))
                with self.assertRaisesRegex(BotProtocolError, "ambiguous_reply"):
                    await search_page("000971", "fixture", bot_cursor(path, "fixture"), reserve,
                                      AsyncMock(return_value=True))
                self.assertEqual(bot_cursor(path, "fixture")["response"]["outgoing"], 2)
        fake.send_message.assert_not_awaited()
        fake.assert_not_awaited()
        group.text = ""
        group.style = KeyboardButtonStyle(icon=123)
        fake.return_value = [SimpleNamespace(id=123, attributes=[DocumentAttributeCustomEmoji("👥", InputStickerSetEmpty())])]
        self.assertIs(callback(menu, GROUP_BUTTONS, await emoji_labels(fake, menu)), group)
        self.assertEqual(fake.await_args.args[0].document_id, [123])

    async def test_bot_recovery_polls_without_repeating_filter_action(self):
        from parser_search_bot import BotProtocolError, NEXT_PAGE, callback, search_page, signature

        fake = AsyncMock()
        fake.is_user_authorized.return_value = True
        intermediate = SimpleNamespace(id=31, out=False, raw_text="Channels\n@not_a_group",
                                       buttons=[], get_entities_text=lambda _: [])
        body = "[AD] Sponsor\n\n👥 Astronomy\n\nPage 1/2\nSort by relevance and activity"
        ad = MessageEntityTextUrl(5, len("Sponsor"), "https://t.me/sky_sponsor")
        offset = len(body[:body.index("Astronomy")].encode("utf-16-le")) // 2
        group = MessageEntityTextUrl(offset, len("Astronomy"), "https://t.me/sky_group")
        confirmed = SimpleNamespace(id=31, out=False, raw_text=body, buttons=None,
                                    reply_markup=ReplyInlineMarkup([
                                        KeyboardButtonRow([KeyboardButton("All", InlineButtonTypeCallback(b"fixture-all")),
                                                           KeyboardButton("📣", InlineButtonTypeCallback(b"fixture-channels"))]),
                                        KeyboardButtonRow([KeyboardButton("🔄👤Member", InlineButtonTypeCallback(b"fixture-sort")),
                                                           KeyboardButton("➡️", InlineButtonTypeCallback(b"fixture-next"))]),
                                    ]), get_entities_text=lambda _: [(ad, "Sponsor"), (group, "Astronomy")])
        fake.get_messages.side_effect = [[intermediate], [confirmed], [intermediate]]
        reserve = AsyncMock()
        checkpoint = {"phase": "filter", "pages": 0, "inflight": True,
                      "pending": {"action": "filter", "threshold": 31}}
        with (patch("parser_search_bot.TelegramClient", return_value=fake),
              patch("parser_search_bot.REPLY_POLL_INTERVAL", 0)):
            links, next_state = await search_page("000971", "fixture", checkpoint, reserve, AsyncMock(return_value=True))
            with patch("parser_search_bot.REPLY_TIMEOUT", 1), patch("parser_search_bot.REPLY_POLL_INTERVAL", 2), \
                    self.assertRaisesRegex(BotProtocolError, "group_filter_unconfirmed"):
                await search_page("000971", "fixture", checkpoint, reserve, AsyncMock(return_value=True))
        fake.send_message.assert_not_awaited()
        fake.assert_not_awaited()
        self.assertEqual(fake.get_messages.await_count, 3)
        self.assertTrue(reserve.await_args.args[0]["response"]["edited"])
        self.assertEqual([link["url"] for link in links], ["https://t.me/sky_group"])
        self.assertEqual((next_state["pages"], next_state["total_pages"], next_state["done"]), (1, 2, False))
        for variant in ("➡️", "➡︎", "→", "➜"):
            button = SimpleNamespace(text=variant, button=SimpleNamespace(type=InlineButtonTypeCallback(b"next")))
            self.assertIs(callback(SimpleNamespace(buttons=[[button]]), NEXT_PAGE), button)
        next_page = SimpleNamespace(**(vars(confirmed) | {
            "id": 36, "raw_text": "👥 @second_group\nPage 2/2", "get_entities_text": lambda _: [],
        }))
        my = SimpleNamespace(id=37, out=True, raw_text="👤My")
        counters = SimpleNamespace(id=38, out=False, raw_text="Searches: 1 / 10\nPages Viewed: 5 / 100")
        fake.get_messages.side_effect = [[confirmed, next_page, my, counters]]
        observe = AsyncMock()
        with patch("parser_search_bot.TelegramClient", return_value=fake):
            links, state = await search_page("000971", "fixture", checkpoint, reserve, AsyncMock(return_value=True),
                                             authorize_action=AsyncMock(side_effect=AssertionError), observe_quota=observe)
        self.assertEqual((state["message"], state["page"], state["total_pages"]), (36, 2, 2))
        self.assertEqual({link["url"] for link in links}, {"https://t.me/sky_group", "https://t.me/second_group"})
        observe.assert_awaited_once_with({"message_id": 38, "searches": [1, 10], "pages_viewed": [5, 100]})
        fake.get_messages.side_effect = [confirmed, [next_page, my, counters], [confirmed, next_page, my, counters]]
        authorization = AsyncMock(side_effect=AssertionError)
        with (patch("parser_search_bot.TelegramClient", return_value=fake), patch("parser_search_bot.ACTION_DELAY", 0)):
            links, state = await search_page("000971", "fixture", {
                "phase": "groups", "message": 31, "page": 1, "pages": 1, "signature": signature(confirmed),
                "total_pages": 2,
            }, reserve, AsyncMock(return_value=True), authorize_action=authorization)
        authorization.assert_not_awaited()
        self.assertEqual((state["page"], state["done"]), (2, True))
        self.assertEqual([link["url"] for link in links], ["https://t.me/second_group"])

    async def test_bot_floodwait_and_uncertain_action_never_repost(self):
        from parser_search_bot import search_page

        fake = AsyncMock()
        fake.is_user_authorized.return_value = True
        fake.get_messages.return_value = []
        fake.send_message.side_effect = FloodWaitError(request=None, capture=13)
        reserve = AsyncMock()
        can_continue = AsyncMock(return_value=True)
        with patch("parser_search_bot.TelegramClient", return_value=fake), patch("parser_search_bot.ACTION_DELAY", 0):
            with self.assertRaisesRegex(ValueError, "unconfirmed_action"):
                await search_page("000777", "fixture", {"inflight": True}, reserve, can_continue)
            fake.send_message.assert_not_awaited()
            with self.assertRaises(DialogSyncError) as caught:
                await search_page("000777", "fixture", {}, reserve, can_continue)
        self.assertEqual((caught.exception.category, caught.exception.retry_after), ("rate_limit", 13))
        self.assertEqual([call.args[0] for call in reserve.await_args_list],
                         [{"inflight": True, "pending": {"action": "query", "after": 0}}, {}])
        fake.send_message.assert_awaited_once()

    async def test_global_search_sets_groups_only(self):
        client = AsyncMock(return_value=SimpleNamespace(chats=[]))
        client.is_user_authorized.return_value = True
        metrics = {}
        with patch("group_discovery_telegram.TelegramClient", return_value=client):
            self.assertEqual(await discover_public_groups("000001", query="Synthetic topic", global_groups=True,
                                                         search_metrics=metrics), [])
        self.assertIsInstance(client.await_args.args[0], SearchGlobalRequest)
        self.assertTrue(client.await_args.args[0].groups_only)
        self.assertEqual(metrics, {"returned": 0, "excluded": 0})

    async def test_search_uses_public_metadata_only(self):
        entity = Channel(123, "Synthetic", None, now(), megagroup=True, left=True, access_hash=42, username="synthetic",
                         default_banned_rights=ChatBannedRights(until_date=None, send_docs=True))
        private = Channel(124, "Private fixture", None, now(), megagroup=True, access_hash=43)
        client = AsyncMock()
        client.is_user_authorized.return_value = True
        client.side_effect = [
            SimpleNamespace(chats=[entity, private, entity]),
            SimpleNamespace(chats=[entity], full_chat=SimpleNamespace(about="Public description", participants_count=52)),
        ]
        with patch("group_discovery_telegram.TelegramClient", return_value=client):
            result = await discover_public_groups("000001", query="Робота", limit=10)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["status"], "limited")
        self.assertTrue(result[0]["rights"]["text"])
        self.assertFalse(result[0]["rights"]["document"])
        self.assertIsNone(result[0]["account_rights"]["text"])
        self.assertIsInstance(client.await_args_list[0].args[0], SearchRequest)
        self.assertIsInstance(client.await_args_list[1].args[0], GetFullChannelRequest)
        self.assertEqual(client.await_count, 2)
        client.disconnect.assert_awaited_once()

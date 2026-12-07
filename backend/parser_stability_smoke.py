"""Офлайн-перевірка Parser V3 із тестовим годинником на копіях SQLite."""

import argparse
import asyncio
import json
from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# These fixtures import application modules with synthetic settings and clients.
from test_classification_queue_api import ASGITransport, AsyncClient
from test_group_discovery import snapshot

from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.tl.types import InlineButtonTypeCallback, KeyboardButton, KeyboardButtonRow, ReplyInlineMarkup

import group_discovery_api as native_api
import parser_source_registry as sources
import parser_web_api as web_api
import parser_web_search as web
from backup_sqlite import copy_database, verify
from coordinator_service import account_coordinator
from database import enable_foreign_keys, init_db
from group_discovery_service import GroupDiscovery
from parser_catalog import import_rows, source_details
from parser_source_api import router as source_router


FIXTURE_NAME = "gramgpt_stability_fixture"


class Clock(datetime):
    instant = datetime.now(timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)


class BotDialog:
    def __init__(self, checkpoint, title):
        self.title = title
        self.messages = {}
        self.posted = []
        self.clicks = []
        pending = checkpoint.get("pending", {})
        self.latest = pending.get("threshold", 0)
        if pending.get("action") in {"filter", "next"} and self.latest:
            self.page(self.latest, 1)

    def message(self, message_id, text, buttons=(), *, outgoing=False):
        rows = [KeyboardButtonRow([KeyboardButton(label, InlineButtonTypeCallback(data))
                                  for label, data in buttons])] if buttons else []
        self.messages[message_id] = SimpleNamespace(
            id=message_id, out=outgoing, raw_text=text, buttons=None, reply_markup=ReplyInlineMarkup(rows),
            get_entities_text=lambda _: [],
        )
        return self.messages[message_id]

    def page(self, message_id, page):
        self.message(message_id, f"Groups\nPage {page}/2\n{self.title} · @{FIXTURE_NAME}",
                     [("➡️", b"fixture-next")] if page == 1 else [])

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def is_user_authorized(self):
        return True

    async def get_input_entity(self, peer):
        return peer

    async def get_messages(self, peer, *, ids=None, limit=None, min_id=0):
        if ids is not None:
            return self.messages.get(ids)
        return [self.messages[key] for key in sorted(self.messages, reverse=True) if key > min_id][:limit]

    async def send_message(self, peer, word, **kwargs):
        assert word != "/start" and word not in self.posted
        self.posted.append(word)
        sent = self.message(self.latest + 1, word, outgoing=True)
        self.latest += 2
        self.message(self.latest, "Page 1/2", [("👥", b"fixture-groups"), ("📣", b"fixture-channels")])
        return sent

    async def __call__(self, callback):
        assert callback.data in {b"fixture-groups", b"fixture-next"}
        self.clicks.append(callback.data)
        self.page(callback.msg_id, 2 if callback.data == b"fixture-next" else 1)


async def simulate(backup):
    with TemporaryDirectory(prefix="gramgpt-parser-24h-") as directory, ExitStack() as patches:
        work = Path(directory)
        names = ("gramgpt.db", "parser_v3_web.db", "parser_v3.db", "parser_v3_sources.db", "coordinator.db")
        for name in names:
            verify(backup / name)
            copy_database(backup / name, work / name)
        main, web_path, catalog, registry, coordinator_path = (work / name for name in names)
        engine = create_async_engine(f"sqlite+aiosqlite:///{main.as_posix()}")
        event.listen(engine.sync_engine, "connect", enable_foreign_keys)
        try:
            with patch("database.engine", engine):
                await init_db()
        finally:
            await engine.dispose()
        web.init(web_path)
        options = web.status(web_path)["options"]
        preset = options["preset_id"]
        accounts = web.verification_accounts(options)
        words = [query.removeprefix("site:t.me ") for query in web.queries(options)]
        title = words[0]
        assert accounts and words
        for module in ("parser_web_search", "parser_source_registry", "parser_web_api",
                       "group_discovery_api", "group_discovery_service"):
            patches.enter_context(patch(f"{module}.now", lambda: Clock.instant))
        for module in ("coordinator_service", "automation_control"):
            patches.enter_context(patch(f"{module}.datetime", Clock))
        for module in ("parser_web_api", "group_discovery_service"):
            patches.enter_context(patch(f"{module}.WEB_DB", web_path))
            patches.enter_context(patch(f"{module}.CATALOG", catalog))
        patches.enter_context(patch("group_discovery_api.CATALOG", catalog))
        patches.enter_context(patch.object(account_coordinator, "db_path", coordinator_path))
        patches.enter_context(patch("parser_search_bot.ACTION_DELAY", 0))
        patches.enter_context(patch("parser_web_api.authorize_bot_action", new_callable=AsyncMock, return_value=None))
        patches.enter_context(patch("parser_web_search.protect", lambda value, **kw: b"mock-key"))
        patches.enter_context(patch("parser_web_search.serper_available", return_value=100))
        for provider in ("exa", "serper", "tavily"):
            engine_state = next(row for row in web.status(web_path)["engines"] if row["id"] == provider)
            if engine_state["enabled"] and engine_state["has_key"]:
                web.engine_config(provider, True, engine_state["cap"], None, False, True, web_path,
                                  free_credits=100)

        calls, looked_up, imports = [], [], []
        def find(provider, query, key):
            calls.append((provider, query))
            return [{"url": f"https://t.me/{FIXTURE_NAME}", "title": title, "kind": "supergroup", "members": 150}]

        async def lookup(phone, *, query=None, username=None, search_metrics=None, **kwargs):
            looked_up.append(bool(username))
            if username is not None and username != FIXTURE_NAME:
                return []
            if search_metrics is not None:
                search_metrics.update(returned=1, excluded=0)
            return [{**snapshot(-100009999991, title, False), "username": FIXTURE_NAME,
                     "members": 150, "description": title}]

        def load(source, path, allowed):
            assert source["state"] == "approved" and allowed()
            counts = import_rows(path, [{"username": FIXTURE_NAME, "title": title, "type": "chat"}],
                                 source_details("tgsonar"))
            imports.append(counts["new"])
            return counts

        offline_adapters = {provider: (lambda *args: ([], "")) for provider in sources.ADAPTERS}
        patches.enter_context(patch.object(sources, "ADAPTERS", offline_adapters))
        patches.enter_context(patch("group_discovery_service.discover_public_groups", side_effect=lookup))
        start = Clock.instant
        bot = None
        before_export = None
        before_active = None
        settings = account_coordinator.get_settings()
        has_export = False

        for half in range(2):
            engine = create_async_engine(f"sqlite+aiosqlite:///{main.as_posix()}")
            sessions = async_sessionmaker(engine, expire_on_commit=False)

            async def session():
                async with sessions() as db:
                    yield db

            app = FastAPI()
            app.include_router(web_api.router(web_path, sessions))
            app.include_router(source_router(registry, catalog, sessions))
            app.include_router(native_api.group_discovery_router(session, web_path))
            prefix = "/api/group-search"
            try:
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    async def post(path, **kwargs):
                        result = await client.post(prefix + path, **kwargs)
                        assert result.is_success, (path, result.status_code, result.text[:250])
                        return result

                    async def export(scope):
                        result = await post(f"/presets/{preset}/usernames", json={"scope": scope})
                        names = result.content.decode("utf-8").splitlines()
                        assert len(names) == len(set(names)) and all(name.startswith("@") for name in names)
                        return set(names)

                    current = (await client.get(prefix + "/web/settings")).json()["options"]
                    assert (current["preset_id"], web.verification_accounts(current)) == (preset, accounts)
                    if half == 0:
                        before_export = await export("all")
                        before_active = await export("preset")
                        saved = (await client.get(prefix + "/web/bot")).json()
                        async with sessions() as db:
                            run = await db.get(web_api.GroupSearchRun, saved["id"])
                            checkpoint = web_api.bot_cursor(web_path, web_api.bot_token(run))
                        bot = BotDialog(checkpoint, title)
                        patches.enter_context(patch("parser_search_bot.TelegramClient", return_value=bot))
                        await post("/web/bot/start", json={"authorized": True, "pages": saved["page_limit"]})
                        await post(f"/presets/{preset}/run?coordinated=true")
                    await post("/web/control/start")
                    await post("/sources/control/start")
                    verification = (await client.get(prefix + "/web/verification")).json()["state"]
                    if verification != "running":
                        await post("/web/verification/" + ("resume" if verification == "paused" else "start"))
                    for hour in range(half * 12, (half + 1) * 12):
                        Clock.instant = start + timedelta(hours=hour)
                        for heartbeat in range(2):
                            Clock.instant += timedelta(minutes=heartbeat)
                            await asyncio.to_thread(web.tick, web_path, catalog, urls=find,
                                                    archive=lambda: "fixture-archive", available=lambda _, **kwargs: 100)
                            await asyncio.to_thread(sources.tick, registry, catalog, load=load,
                                                    planned=("fixture", words))
                            await web_api.reconcile(sessions, web_path, catalog,
                                                    batch_limit=settings["task_concurrency"])
                            async with sessions() as db:
                                dispatcher = GroupDiscovery(account_coordinator)
                                await dispatcher.prepare(db, settings, settings["task_concurrency"])
                                task = await account_coordinator.claim_task(db, ("group_search",), settings=settings)
                                if task:
                                    task_id, attempt = task.id, task.attempts
                                    try:
                                        await dispatcher.search_task(db, task)
                                    except web_api.BotProtocolError as exc:
                                        assert str(exc) == "previous_unconfirmed_action"
                                        await account_coordinator.fail_task(db, task_id, attempt=attempt, error=exc)
                                    else:
                                        await account_coordinator.finish_task(db, task_id, attempt=attempt, success=True)
                    if half == 0:
                        await post("/web/control/pause")
                        await post("/sources/control/pause")
                        web.init(web_path)
                        sources.init(registry)
                    else:
                        assert before_export <= await export("all")
                        active_export = await export("preset")
                        assert before_active <= active_export
                        has_export = bool(active_export)
                        await export("last_24h")
            finally:
                await engine.dispose()
        Clock.instant = start + timedelta(hours=24)
        assert len(calls) == len(set(calls))
        assert looked_up and bot.clicks and has_export
        with closing(web.connect(web_path)) as db:
            assert db.execute("SELECT count(*) FROM request WHERE status='reserved'").fetchone()[0] == 0
        print(json.dumps({"hours": 24, "preset": preset, "configured_accounts": len(accounts),
                          "mock_web_requests": len(calls), "mock_bot_queries": len(bot.posted),
                          "mock_bot_callbacks": len(bot.clicks), "mock_telegram_lookups": len(looked_up),
                          "mock_web_by_provider": dict(Counter(provider for provider, _ in calls)),
                          "catalog_imports": len(imports), "catalog_new": sum(imports),
                          "retained_export_names": len(before_export), "retained_preset_names": len(before_active),
                          "mock_new_unique_preset_names": len(active_export - before_active)},
                         ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("--advance-days", type=int, default=0,
                        help="Змістити тестовий годинник для перевірки завершення строку кешу")
    args = parser.parse_args()
    Clock.instant += timedelta(days=args.advance_days)
    asyncio.run(simulate(args.backup.resolve()))

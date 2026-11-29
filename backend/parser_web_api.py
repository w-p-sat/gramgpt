import asyncio
import logging
from contextlib import asynccontextmanager, closing
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import func, select

from automation_control import automation_allowed
from group_discovery_models import DiscoveredGroup, GroupSearchRun
from group_discovery_service import ACTIVE, SearchFilters, SearchOptions, eligible_account, new_run
from parser_catalog import CATALOG, import_rows
from parser_service import write_transaction
from parser_source_api import control_verification
from parser_web_providers import KEYLESS, PROVIDERS, UNAVAILABLE
from parser_web_search import WEB_DB, configure, connect, control, engine_config, history, init, queries, refresh_tavily, status, tick

Provider = Literal["commoncrawl", "tavily", "serper", "exa", "wikimedia"]


class Options(BaseModel):
    topics: str = Field("", max_length=12000)
    countries: str = Field("", max_length=12000)
    cities: str = Field("", max_length=12000)
    professions: str = Field("", max_length=12000)
    keywords: str = Field("", max_length=500000)
    minutes: int = Field(60, ge=15, le=43200)
    verification_account: int | None = Field(None, gt=0)


class Engine(BaseModel):
    enabled: bool
    cap: int = Field(ge=1, le=2500)
    key: SecretStr | None = None
    remove: bool = False
    free_account: bool = False


def router(path=WEB_DB, sessions=None):
    api = APIRouter(prefix="/api/group-search/web", tags=["Parser V3"])

    @api.get("/settings")
    def settings():
        data = status(path)
        return {**data, "options": {**Options().model_dump(), **data["options"]}, "unavailable": UNAVAILABLE,
                "keyless": sorted(KEYLESS)}

    @api.put("/settings")
    def save(data: Options):
        options = data.model_dump()
        configure(options, path)
        return {"queries": len(queries(options))}

    @api.put("/engine/{provider}")
    def engine(provider: Provider, data: Engine):
        key = data.key.get_secret_value() if data.key else None
        if (data.cap > PROVIDERS[provider][1] or provider in KEYLESS and key
                or key and (len(key) > 512 or not key.isascii() or not key.isprintable() or any(ch.isspace() for ch in key))):
            raise HTTPException(422, "Некоректний ліміт або ключ для джерела")
        try:
            engine_config(provider, data.enabled, data.cap, key, data.remove, data.free_account, path)
        except ValueError as error:
            raise HTTPException(422, str(error))
        except OSError:
            raise HTTPException(503, "Не вдалося зберегти ключ у сховищі Windows")
        return {"ok": True}

    @api.get("/history")
    def requests(offset: Annotated[int, Query(ge=0)] = 0):
        return {"items": history(path, offset)}

    @api.post("/engine/tavily/usage")
    def tavily_usage():
        try:
            refresh_tavily(path)
        except ValueError as error:
            raise HTTPException(409, str(error))
        except Exception:
            raise HTTPException(503, "Не вдалося отримати стан Tavily через API використання")
        return {"ok": True}

    @api.post("/control/{action}")
    async def change(action: Literal["start", "pause", "stop"]):
        current = await asyncio.to_thread(status, path)
        if action == "start" and not any(engine["enabled"] for engine in current["engines"]):
            raise HTTPException(409, "Увімкніть хоча б одну пошукову систему")
        await asyncio.to_thread(control, {"start": "running", "pause": "paused", "stop": "stopped"}[action], path)
        if sessions:
            await control_verification(sessions, current["run_id"], action)
        return {"ok": True}

    return api


def pending(path):
    with closing(connect(path)) as db:
        return [row[0] for row in db.execute("""SELECT username FROM pending WHERE run_id IS NULL
                    GROUP BY username ORDER BY min(request_id),username LIMIT 10""")]


def apply_checks(path, catalog, run_id, verified):
    with closing(connect(path)) as db:
        rows = db.execute("""SELECT pending.*, request.provider, request.at FROM pending
                             JOIN request ON request.id=pending.request_id WHERE pending.run_id=? ORDER BY request.id""",
                          (run_id,)).fetchall()
        for row in rows:
            snapshot = verified.get(row["username"])
            if snapshot:
                name, _, _, terms = PROVIDERS[row["provider"]]
                details = ("web-" + row["provider"], terms, "provider-terms", name)
                imported = import_rows(catalog, [{**snapshot, "observed_at": row["at"]}], details)
            else:
                imported = {"new": 0}
            with db:
                db.execute("UPDATE request SET new_groups=new_groups+? WHERE id=?", (imported["new"], row["request_id"]))
                db.execute("DELETE FROM pending WHERE run_id=? AND request_id=? AND username=?",
                           (run_id, row["request_id"], row["username"]))
        with db:
            db.execute("UPDATE config SET run_id=NULL WHERE run_id=?", (run_id,))


async def reconcile(sessions, path, catalog):
    config = await asyncio.to_thread(status, path)
    if config["state"] != "running":
        return
    run_id = config["run_id"]
    if run_id:
        async with sessions() as db:
            run = await db.get(GroupSearchRun, run_id)
            if run and run.status == "paused":
                # Recover a verification paused by the coordinator during an application restart.
                if await db.scalar(select(automation_allowed())):
                    await control_verification(sessions, run_id, "start")
                return
            if run and run.status in ACTIVE:
                return
            if not run or run.status != "completed":
                with closing(connect(path)) as local, local:
                    local.execute("UPDATE pending SET run_id=NULL WHERE run_id=?", (run_id,))
                    local.execute("UPDATE config SET run_id=NULL WHERE run_id=?", (run_id,))
                return
            names = [name.removeprefix("@").lower() for name in run.queries]
            matches = await db.scalars(select(DiscoveredGroup).where(
                func.lower(DiscoveredGroup.username).in_(names),
                DiscoveredGroup.checked_at >= run.started_at,
                DiscoveredGroup.kind.in_(("group", "supergroup")), DiscoveredGroup.status != "unavailable",
                func.json_extract(DiscoveredGroup.metadata_json, "$.checked_account_id") == run.account_id,
            ))
            verified = {row.username.lower(): {
                "telegram_id": row.id, "username": row.username, "title": row.title, "description": row.description,
                "kind": row.kind, "language": row.language, "country": row.geography, "members": row.members,
            } for row in matches}
        await asyncio.to_thread(apply_checks, path, catalog, run_id, verified)
        return
    account = config["options"].get("verification_account")
    names = await asyncio.to_thread(pending, path)
    if not account or not names:
        return
    async with sessions() as db:
        await write_transaction(db)
        if (not await db.scalar(select(automation_allowed())) or not await eligible_account(db, account)
                or await db.scalar(select(GroupSearchRun.id).where(GroupSearchRun.status.in_(ACTIVE)).limit(1))):
            return
        run = await new_run(db, SearchOptions(account_id=account, queries=["@" + name for name in names],
                            filters=SearchFilters(kinds=["group", "supergroup"], check_rights=True,
                                                  open_only=False, available_only=False)))
        run_id = run.id
        await db.commit()
    with closing(connect(path)) as local, local:
        local.executemany("UPDATE pending SET run_id=? WHERE username=? AND run_id IS NULL", ((run_id, name) for name in names))
        local.execute("UPDATE config SET run_id=? WHERE id=1", (run_id,))
    current = await asyncio.to_thread(status, path)
    if current["state"] != "running":
        await control_verification(sessions, run_id, "pause" if current["state"] == "paused" else "stop")


@asynccontextmanager
async def worker(sessions, path=WEB_DB, catalog=CATALOG):
    await asyncio.to_thread(init, path)
    stop = asyncio.Event()

    async def loop():
        while not stop.is_set():
            try:
                await asyncio.to_thread(tick, path, catalog)
                if not stop.is_set():
                    await reconcile(sessions, path, catalog)
            except Exception as error:
                logging.getLogger(__name__).error("Помилка циклу вебпошуку Parser V3 (%s)", type(error).__name__)
            try:
                await asyncio.wait_for(stop.wait(), 10)
            except TimeoutError:
                continue

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        stop.set()
        await task

import asyncio
import json
import logging
from contextlib import asynccontextmanager, closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from zipfile import BadZipFile

from fastapi import APIRouter, Body, HTTPException, Query
from ijson import JSONError
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from automation_control import automation_allowed
from group_discovery_models import DiscoveredGroup, GroupSearchRun
from group_discovery_service import ACTIVE, SearchFilters, SearchOptions, add_event, eligible_account, new_run
from models import CoordinatorTask
from parser_catalog import file_rows, import_rows, search, source_details
from parser_service import write_transaction
from parser_targets import assess
from parser_web_search import active_target, fingerprint, queries
from parser_source_providers import PROVIDERS, TERMS
from parser_source_registry import (
    CATALOG, REGISTRY, configure, connect, control, decision, init, list_rows, log, metrics, now, state, tick,
)


class Settings(BaseModel):
    query: str = Field(min_length=2, max_length=160)
    providers: list[Literal["github", "huggingface", "zenodo", "kaggle", "wikimedia"]] = Field(max_length=5)
    minutes: int = Field(ge=60, le=43200)
    verification_account: int | None = Field(None, gt=0)
    auto_licensed: bool = False


class Decision(BaseModel):
    license: str | None = Field(None, max_length=40)
    attribution: str | None = Field(None, max_length=250)
    evidence: str | None = Field(None, max_length=800)


async def control_verification(sessions, run_id, action):
    if run_id is None:
        return
    async with sessions() as db:
        await write_transaction(db)
        run = await db.get(GroupSearchRun, run_id)
        if not run or run.status not in ACTIVE:
            return
        target = {"start": "running", "pause": "paused", "stop": "stopped"}[action]
        if target == "running" and not await eligible_account(db, run.account_id):
            return
        if run.status == target:
            return
        run.status = target
        if target == "stopped":
            run.finished_at = now().isoformat()
        if target != "running" and run.task_id:
            task = await db.get(CoordinatorTask, run.task_id)
            if task and task.status == "pending":
                task.status, task.finished_at = "failed", now().replace(tzinfo=None)
                run.task_id = None
        add_event(db, run, target)
        await db.commit()


def router(path=REGISTRY, catalog=CATALOG, sessions=None):
    api = APIRouter(prefix="/api/group-search/sources", tags=["Parser V3"])

    @api.post("/import-file")
    def import_file(
        content: Annotated[bytes, Body(media_type="application/octet-stream", max_length=10_000_000)],
        extension: Literal["txt", "csv", "json", "xlsx"],
        url: Annotated[str, Query(max_length=400)],
        license: Annotated[str, Query(max_length=40)],
        attribution: Annotated[str, Query(max_length=160)],
    ):
        try:
            details = source_details("manual-catalog", url, license, attribution)
            with TemporaryDirectory() as directory:
                source = Path(directory) / f"catalog.{extension}"
                source.write_bytes(content)
                counts = import_rows(catalog, file_rows(source), details, only_new=True)
        except (ValueError, BadZipFile, JSONError) as error:
            raise HTTPException(422, str(error)) from None
        with closing(connect(path)) as db, db:
            log(db, "imported", details=counts)
        return counts
    limit_type = Annotated[int, Query(ge=1, le=100)]
    offset_type = Annotated[int, Query(ge=0)]

    @api.get("/settings")
    def get_settings():
        return {**state(path), "available_providers": list(PROVIDERS), "terms": TERMS}

    @api.put("/settings")
    def settings(data: Settings):
        query = data.query.strip()
        if len(query) < 2:
            raise HTTPException(422, "Введіть пошуковий запит")
        configure(query, list(dict.fromkeys(data.providers)), data.minutes, data.verification_account, path,
                  auto_licensed=data.auto_licensed)
        return state(path)

    @api.post("/control/{action}")
    async def run(action: Literal["start", "pause", "stop"]):
        await asyncio.to_thread(control, action, path)
        current = await asyncio.to_thread(state, path)
        if sessions:
            await control_verification(sessions, current["verification_run"], action)
        return current

    @api.get("/registry")
    def registry(status: Literal["review", "approved", "rejected", "unavailable"] | None = None,
                 limit: limit_type = 25, offset: offset_type = 0):
        return list_rows("source", limit, offset, path, status)

    @api.get("/events")
    def events(limit: limit_type = 25, offset: offset_type = 0):
        return list_rows("event", limit, offset, path)

    @api.get("/stats")
    def stats():
        return metrics(path, catalog)

    @api.post("/registry/{key}/{action}")
    def decide(key: int, action: Literal["approve", "reject", "review"], data: Decision):
        try:
            decision(key, action, data.license, data.attribution, data.evidence, path)
        except LookupError:
            raise HTTPException(404, "Джерело не знайдено")
        except ValueError as error:
            raise HTTPException(422, str(error))
        return {"ok": True}

    return api


async def queue_checks(sessions, path, catalog, *, target=None, filters=None):
    config = await asyncio.to_thread(state, path)
    account = config["verification_account"]
    at = now()
    if config["state"] != "running" or not account or config["verify_after"] and config["verify_after"] > at.isoformat():
        return
    offset = config["verification_offset"]
    candidates = await asyncio.to_thread(search, catalog, limit=50, offset=offset)
    with closing(connect(path)) as registry:
        links = registry.execute("""SELECT id,username FROM source WHERE username!='' AND state='review'
                                    AND id>? ORDER BY id LIMIT 2""", (config["verification_link_offset"],)).fetchall()
    link_offset = links[-1]["id"] if links else 0
    inventory = [{"username": row["username"]} for row in links] + candidates
    names = list(dict.fromkeys(row["username"] for row in inventory
                              if target is None or assess(row, target, filters)[0] == "candidate"))
    if names:
        async with sessions() as db:
            await write_transaction(db)
            if (not await db.scalar(select(automation_allowed())) or not await eligible_account(db, account)
                    or await db.scalar(select(GroupSearchRun.id).where(GroupSearchRun.status.in_(ACTIVE)).limit(1))):
                return
            recent = set(await db.scalars(select(func.lower(DiscoveredGroup.username)).where(
                func.lower(DiscoveredGroup.username).in_(names),
                DiscoveredGroup.checked_at >= (at - timedelta(days=7)).isoformat(),
            )))
            pending = ["@" + name for name in names if name not in recent][:10]
            if pending and (await asyncio.to_thread(state, path))["state"] == "running":
                run = await new_run(db, SearchOptions(account_id=account, queries=pending,
                                    filters=SearchFilters(check_rights=True, open_only=False, available_only=False)))
                run_id = run.id
                await db.commit()
            else:
                run_id = None
        if candidates:
            last = next((index for index, row in enumerate(candidates, 1) if pending and row["username"] == pending[-1][1:]), 0)
            offset += last if len(pending) == 10 and last else len(candidates)
        else:
            offset = 0
    else:
        run_id, offset = None, offset + len(candidates) if candidates else 0
    with closing(connect(path)) as db, db:
        db.execute("UPDATE settings SET verification_offset=?, verification_link_offset=?, verify_after=? WHERE id=1",
                   (offset, link_offset, (at + timedelta(hours=1)).isoformat()))
        if run_id:
            db.execute("UPDATE settings SET verification_run=? WHERE id=1", (run_id,))
            log(db, "verification_queued", details={"run": run_id, "groups": len(pending)})


@asynccontextmanager
async def worker(sessions, path=REGISTRY, catalog=CATALOG):
    await asyncio.to_thread(init, path)
    stop = asyncio.Event()

    async def loop():
        while not stop.is_set():
            try:
                target, filters = await asyncio.to_thread(active_target) if path == REGISTRY else (None, {})
                plan = None
                if target is not None and (await asyncio.to_thread(state, path))["state"] == "running":
                    options = {"target": target.model_dump()}
                    terms = [word.removeprefix("site:t.me ") for word in queries(options)]
                    plan = (fingerprint(json.dumps(terms)), terms)
                await asyncio.to_thread(tick, path, catalog, stopping=stop.is_set, planned=plan)
                if not stop.is_set() and target is None:
                    await queue_checks(sessions, path, catalog, target=target, filters=filters)
            except Exception:
                logging.getLogger(__name__).exception("Помилка циклу пошуку джерел Parser V3")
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

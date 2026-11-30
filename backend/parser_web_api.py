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
from parser_web_search import (
    WEB_DB, configure, connect, control, diagnostics, engine_config, fingerprint, history, init, known_candidates,
    now, queries, recent_verdict, refresh_tavily, status, tick,
)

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

    @api.get("/diagnostics")
    def audit(request_id: Annotated[int | None, Query(gt=0)] = None, offset: Annotated[int, Query(ge=0)] = 0):
        return diagnostics(path, request_id, offset)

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


def pending(path, catalog=None):
    with closing(connect(path)) as db, db:
        if catalog is not None:
            names = [row[0] for row in db.execute("SELECT username FROM pending WHERE run_id IS NULL")]
            instant = now()
            for index in range(0, len(names), 500):
                batch = names[index:index + 500]
                known = known_candidates(catalog, batch, instant)
                for name in batch:
                    reason = known.get(name) or recent_verdict(db, name, instant)
                    if not reason:
                        continue
                    entry = db.execute("DELETE FROM pending WHERE username=? COLLATE NOCASE AND run_id IS NULL RETURNING request_id",
                                       (name,)).fetchone()
                    if entry:
                        db.execute("""UPDATE web_candidate SET outcome='duplicate',reason=?,duplicate=1
                                    WHERE request_id=? AND fingerprint=?""", (reason, entry[0], fingerprint(name)))
        return [row[0] for row in db.execute("""
            WITH first_seen AS (
                SELECT p.username,r.provider,min(p.request_id) AS first_id FROM pending p
                JOIN request r ON r.id=p.request_id WHERE p.run_id IS NULL GROUP BY p.username,r.provider
            ), ranked AS (
                SELECT username,first_id,row_number() OVER(PARTITION BY provider ORDER BY first_id,username) AS turn
                FROM first_seen
            ) SELECT username FROM ranked GROUP BY username ORDER BY min(turn),min(first_id),username LIMIT 10
        """)]


def record_active_errors(path, run_id, failures):
    with closing(connect(path)) as db, db:
        db.executemany("""UPDATE web_candidate SET outcome='verification_error',reason=?
            WHERE fingerprint=? AND request_id IN (SELECT request_id FROM pending WHERE run_id=? AND username=?)""",
                       ((reason, fingerprint(name), run_id, name) for name, reason in failures.items()))


def apply_checks(path, catalog, run_id, verified, outcomes=None):
    with closing(connect(path)) as db:
        rows = db.execute("""SELECT pending.*, request.provider, request.at FROM pending
                             JOIN request ON request.id=pending.request_id WHERE pending.run_id=? ORDER BY request.id""",
                          (run_id,)).fetchall()
        for row in rows:
            snapshot = verified.get(row["username"])
            outcome = (outcomes or {}).get(row["username"], {})
            classification = outcome.get("outcome", "review" if snapshot else "unknown")
            reason = outcome.get("reason", "legacy_public_group" if snapshot else "legacy_no_verdict")
            duplicate = False
            if snapshot:
                name, _, _, terms = PROVIDERS[row["provider"]]
                details = ("web-" + row["provider"], terms, "provider-terms", name)
                try:
                    receipt = fingerprint(f"{row['provider']}:{row['request_id']}:{row['at']}:{row['username']}")
                    imported = import_rows(catalog, [{**snapshot, "observed_at": row["at"]}], details,
                                           receipt=receipt, only_new=True)
                except Exception:
                    with db:
                        db.execute("UPDATE web_candidate SET outcome='verification_error',reason='catalog_write_failed' WHERE request_id=? AND fingerprint=?",
                                   (row["request_id"], fingerprint(row["username"])))
                    raise
                if imported["conflicts"]:
                    reason, duplicate = "catalog_identity_conflict", True
                elif imported["updated"] or imported.get("duplicates"):
                    reason, duplicate = "telegram_id_or_username_already_in_catalog", True
                elif imported["skipped"]:
                    reason = "catalog_invalid_group"
            else:
                imported = {"new": 0}
            with db:
                removed = db.execute("DELETE FROM pending WHERE run_id=? AND request_id=? AND username=?",
                                     (run_id, row["request_id"], row["username"]))
                if not removed.rowcount:
                    continue
                if classification in {"open", "closed", "review", "channel", "bot_profile", "unavailable"}:
                    names = {row["username"], snapshot["username"].lower()} if snapshot else {row["username"]}
                    db.executemany("""INSERT INTO web_identity VALUES(?,?,?)
                        ON CONFLICT(fingerprint) DO UPDATE SET telegram_id=excluded.telegram_id,checked_at=excluded.checked_at""",
                                   ((fingerprint(name), snapshot["telegram_id"] if snapshot else None, now().isoformat())
                                    for name in names))
                db.execute("UPDATE request SET new_groups=new_groups+? WHERE id=?", (imported["new"], row["request_id"]))
                db.execute("""UPDATE web_candidate SET outcome=?,reason=?,added=?,duplicate=max(duplicate,?),
                    name=CASE WHEN ? IN ('bot_profile','unknown','unavailable') THEN NULL ELSE name END
                    WHERE request_id=? AND fingerprint=?""",
                           (classification, reason, imported["new"], int(duplicate), classification,
                            row["request_id"], fingerprint(row["username"])))
        with db:
            db.execute("UPDATE config SET run_id=NULL WHERE run_id=?", (run_id,))


async def reconcile(sessions, path, catalog):
    config = await asyncio.to_thread(status, path)
    run_id = config["run_id"]
    if run_id:
        async with sessions() as db:
            run = await db.get(GroupSearchRun, run_id)
            if run and run.status in ACTIVE:
                failures = {}
                for position, candidate in enumerate(run.queries):
                    result = run.counters.get("candidate_outcomes", {}).get(str(position), {})
                    if result.get("outcome") == "verification_error":
                        failures[candidate.removeprefix("@").lower()] = result["reason"]
                if failures:
                    await asyncio.to_thread(record_active_errors, path, run_id, failures)
            if run and run.status == "paused":
                # Recover a verification paused by the coordinator during an application restart.
                if config["state"] == "running" and await db.scalar(select(automation_allowed())):
                    await control_verification(sessions, run_id, "start")
                return
            if run and run.status in ACTIVE:
                return
            if not run or run.status != "completed":
                if config["state"] != "running":
                    return
                with closing(connect(path)) as local, local:
                    local.execute("UPDATE pending SET run_id=NULL WHERE run_id=?", (run_id,))
                    local.execute("UPDATE config SET run_id=NULL WHERE run_id=?", (run_id,))
                return
            names = [name.removeprefix("@").lower() for name in run.queries]
            raw_outcomes = run.counters.get("candidate_outcomes", {})
            outcomes = {name: raw_outcomes[str(pos)] for pos, name in enumerate(names) if str(pos) in raw_outcomes}
            matches = await db.scalars(select(DiscoveredGroup).where(
                func.lower(DiscoveredGroup.username).in_(names),
                DiscoveredGroup.checked_at >= run.started_at,
                DiscoveredGroup.checked_at <= run.finished_at,
                DiscoveredGroup.kind.in_(("group", "supergroup")), DiscoveredGroup.status != "unavailable",
                func.json_extract(DiscoveredGroup.metadata_json, "$.checked_account_id") == run.account_id,
            ))
            verified = {}
            for row in matches:
                name = row.username.lower()
                if name in outcomes:
                    continue
                verified[name] = {
                    "telegram_id": row.id, "username": row.username, "title": row.title, "description": row.description,
                    "kind": row.kind, "language": row.language, "country": row.geography, "members": row.members,
                }
                outcomes[name] = {"outcome": "open" if row.status == "limited" else row.status,
                                  "reason": "legacy_public_group"}
            for name, result in outcomes.items():
                if result.get("snapshot") and result["outcome"] in {"open", "closed", "review"}:
                    verified[name] = result["snapshot"]
        await asyncio.to_thread(apply_checks, path, catalog, run_id, verified, outcomes)
        return
    if config["state"] != "running":
        return
    account = config["options"].get("verification_account")
    names = await asyncio.to_thread(pending, path, catalog)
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

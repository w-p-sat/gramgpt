import asyncio
import json
import logging
import re
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from heapq import heapify, heappop, heappush
from itertools import zip_longest
from math import ceil
from typing import Annotated, Literal
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, Field, HttpUrl, PositiveInt, SecretStr, StrictBool, field_validator
from sqlalchemy import and_, func, or_, select, true, update

from automation_control import account_restricted, automation_allowed, coordinator_pause_condition
from group_discovery_models import AUTOMATIC_PRESET, BOT_CHECK, BOT_HISTORY, SEARCH_BOT, WEB_VERIFICATION, DiscoveredGroup, GroupSearchEvent, GroupSearchPreset, GroupSearchRun
from group_discovery_service import ACTIVE, SearchFilters, SearchOptions, add_event, eligible_account, eligible_accounts, latest_native_batch, native_observations, new_run, rank_parser_accounts, recoverable_parser_retry
from group_discovery_telegram import GroupSearchInterrupted
from parser_search_bot import BOT_PROVIDER, HISTORY_PROVIDER, BotProtocolError, check_quota, my_quota, prepare_dialog, read_history_batch, refresh_quota, resumable, search_page, service_limited, session_authorizations, signature
from parser_catalog import CATALOG, import_rows, iter_target_catalog, lookup_usernames
from parser_dispatch import run_periodic
from parser_telegram_load import ParserCoolingDown, shared_pause
from parser_service import write_transaction
from models import CoordinatorControl, CoordinatorRestriction, CoordinatorTask, CoordinatorTaskActivity, TelegramAccount, TelegramAccountAvailability
from parser_source_api import control_verification
from parser_web_providers import KEYLESS, PROVIDERS, UNAVAILABLE, username
from parser_web_search import (
    WEB_DB, cached_verdicts, candidate_audit, capture, configure, connect, control, diagnostics, engine_config, fingerprint, history, init,
    known_candidates, now, preset_options, provider_caps, queries, read_web_findings, recent_verdict,
    record_web_checks, refresh_tavily, status, target_key, tick, verification_accounts, verification_owners, web_findings,
)
from parser_targets import TARGET_GROUPS, TargetCriteria, assess

Provider = Literal["commoncrawl", "tavily", "serper", "exa", "wikimedia", "telediscover"]
VerificationAction = Literal["start", "pause", "resume", "stop"]
StatisticsPeriod = Literal["today", "24h", "all"]
verification_locks = WeakValueDictionary()


def verification_lock(path):
    key = asyncio.get_running_loop(), path.resolve()
    return verification_locks.setdefault(key, asyncio.Lock())
NATIVE_PROVIDER = "telegram-native"


def statistics_since(period: StatisticsPeriod):
    instant = now()
    if period == "today":
        return instant.astimezone(ZoneInfo("Europe/Kyiv")).replace(
            hour=0, minute=0, second=0, microsecond=0,
        ).astimezone(timezone.utc)
    if period == "24h":
        return instant - timedelta(hours=24)
    return None


def verification_state(path, state=None):
    with closing(connect(path)) as db, db:
        if state is not None:
            db.execute("UPDATE candidate_verification SET state=? WHERE id=1", (state,))
        return db.execute("""SELECT v.state,v.run_started_at,c.run_id,c.options FROM candidate_verification v
                             JOIN config c ON c.id=v.id WHERE v.id=1""").fetchone()


def verification_busy_accounts(runs, preset_id, *, idle_failures=(), live_tasks=None):
    return {run.account_id for run in runs
            if not (run.status == "paused"
                    and (run.task_id is None or live_tasks is not None and run.task_id not in live_tasks)
                    and (run.filters.get(SEARCH_BOT) or idle_failures and run.id in idle_failures))
            and (run.filters.get(WEB_VERIFICATION) or run.filters.get(AUTOMATIC_PRESET) != (preset_id or -1))}


async def verification_reservations(db, runs, preset_id):
    paused_searches = [run.id for run in runs if run.status == "paused"
                       and not run.filters.get(WEB_VERIFICATION) and not run.filters.get(SEARCH_BOT)]
    latest = select(func.max(GroupSearchEvent.id)).where(
        GroupSearchEvent.run_id.in_(paused_searches),
    ).group_by(GroupSearchEvent.run_id)
    idle_failures = set(await db.scalars(select(GroupSearchEvent.run_id).where(
        GroupSearchEvent.id.in_(latest),
        GroupSearchEvent.category.in_(("permanent", "failed", "timeout", "unavailable")),
    ))) if paused_searches else set()
    task_ids = [run.task_id for run in runs if run.status == "paused" and run.task_id is not None]
    live_tasks = set(await db.scalars(select(CoordinatorTask.id).where(
        CoordinatorTask.id.in_(task_ids), CoordinatorTask.status.in_(("pending", "running")),
    ))) if task_ids else set()
    return verification_busy_accounts(runs, preset_id, idle_failures=idle_failures, live_tasks=live_tasks)


def queue_audit(path, db, target, filters, catalog, findings):
    names = {row[0].lower() for row in db.execute("SELECT username FROM pending")}
    evidence = {}
    if catalog:
        # A catalog import can supply evidence for an archived web result that never entered the queue.
        candidates = sorted(names | {row[0] for row in db.execute("""
            SELECT DISTINCT name FROM web_candidate WHERE name IS NOT NULL AND outcome='target_review'
        """)})
        for offset in range(0, len(candidates), 500):
            evidence.update(lookup_usernames(catalog, candidates[offset:offset + 500]))
    audit = candidate_audit(path, target, filters, queued_names=names, catalog_evidence=evidence, connection=db)
    by_name = {row["username"]: row for row in audit if row["username"]}
    for name, result in findings.items():
        if result["category"] == "review":
            item = by_name.setdefault(name, {"request_id": result["request_id"], "priority_score": 0})
            item.update(audit_category="candidate", audit_reason="awaiting_telegram")
    for row in db.execute("""SELECT p.username,p.request_id FROM pending p JOIN request r ON p.request_id=r.id
                              WHERE r.provider=?""", (NATIVE_PROVIDER,)):
        by_name.setdefault(row["username"], {"priority_score": 0}).update(
            request_id=row["request_id"], audit_category="candidate", audit_reason="awaiting_telegram")
    return names, by_name


def checked_evidence(row):
    return {**row.metadata_json, "title": row.title, "username": row.username.lower(), "kind": row.kind,
            "language": row.language, "country": row.geography, "status": row.status,
            "description": row.description, "members": row.members}


def recent_checked_group(group, target, account, instant, filters):
    return (group.checked_at >= (instant - timedelta(days=7)).isoformat()
            and (not target.verify_writing or not target.account_rights
                 or group.metadata_json.get("checked_account_id") == account)
            and assess(checked_evidence(group), target, filters, checked=True, account_id=account)[0] != "review")


def store_native_observations(path, runs):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for token, started_at, items in runs:
            request = db.execute("SELECT id FROM request WHERE provider=? AND cycle=?", (NATIVE_PROVIDER, token)).fetchone()
            request_id = request[0] if request else db.execute("""INSERT INTO request(provider,query,at,cycle,status)
                VALUES(?,'',?,?,'ok')""", (NATIVE_PROVIDER, started_at, token)).lastrowid
            for name, identity, checked_at, category, reason in items:
                key = fingerprint(name)
                exists = db.execute("SELECT outcome FROM web_candidate WHERE request_id=? AND fingerprint=?",
                                    (request_id, key)).fetchone()
                if exists and (exists["outcome"] != "pending" or category == "review"):
                    continue
                known = db.execute("SELECT 1 FROM web_candidate WHERE fingerprint=?", (key,)).fetchone()
                if category == "review":
                    if db.execute("INSERT OR IGNORE INTO pending(request_id,username) VALUES(?,?)",
                                  (request_id, name)).rowcount:
                        outcome, reason = "pending", "native_missing_evidence"
                        db.execute("INSERT INTO web_target_decision VALUES(?,?,'native-queue','candidate',?)",
                                   (request_id, key, reason))
                    else:
                        outcome, reason = "duplicate", "already_queued"
                else:
                    outcome = "native_resolved"
                    db.execute("INSERT OR IGNORE INTO candidate_completion VALUES(?,?,?)", (request_id, key, checked_at))
                    db.execute("DELETE FROM pending WHERE username=?", (name,))
                    db.execute("INSERT OR IGNORE INTO web_identity VALUES(?,?,?)", (key, identity, checked_at))
                db.execute("""INSERT INTO web_candidate VALUES(?,?,?,?,?,?,0)
                    ON CONFLICT(request_id,fingerprint) DO UPDATE SET outcome=excluded.outcome,reason=excluded.reason""",
                           (request_id, key, name, outcome, reason, int(bool(known))))
            db.execute("UPDATE request SET count=(SELECT count(*) FROM web_candidate WHERE request_id=?) WHERE id=?",
                       (request_id, request_id))


async def reconcile_native(sessions, path, options, target, filters):
    completed_position = func.coalesce(func.json_extract(GroupSearchRun.counters, "$.native_synced_position"), -1)
    async with sessions() as db:
        runs = {run.id: run for run in await db.scalars(select(GroupSearchRun).where(
            func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET) == options["preset_id"],
            func.json_extract(GroupSearchRun.counters, "$.group_observations").is_not(None),
            completed_position < GroupSearchRun.position,
        ))}
        for run in await latest_native_batch(db, options["preset_id"]):
            if run.counters.get("native_synced_position", -1) < run.position:
                runs[run.id] = run
        payload = []
        positions = {}
        for run in sorted(runs.values(), key=lambda row: row.id):
            identities = await native_observations(db, run)
            groups = await db.scalars(select(DiscoveredGroup).where(
                DiscoveredGroup.id.in_(identities), DiscoveredGroup.username.is_not(None)))
            items = []
            for group in groups:
                name = group.username.lower()
                if username("https://t.me/" + name) != name:
                    continue
                category, reason = assess(checked_evidence(group), target, filters, checked=True,
                                          account_id=options.get("verification_account"))
                items.append((name, group.id, group.checked_at, category, reason))
            if items:
                payload.append((f"native:{run.id}:{run.started_at}", run.started_at, items))
            positions[run.id] = run.position
    if payload:
        await asyncio.to_thread(store_native_observations, path, payload)
    if positions:
        async with sessions() as db:
            for run_id, position in positions.items():
                await db.execute(update(GroupSearchRun).where(
                    GroupSearchRun.id == run_id, completed_position < position,
                ).values(counters=func.json_set(GroupSearchRun.counters, "$.native_synced_position", position)))
            await db.commit()


def source_performance(db, catalog, confirmed_ids, confirmed_names):
    sources = {}

    def counts(source):
        return sources.setdefault(source, {"found": set(), "channels": set(), "confirmed": set(), "duplicates": 0})

    for (provider,) in db.execute("SELECT DISTINCT provider FROM request"):
        counts(provider)
    for row in db.execute("""SELECT r.provider,c.fingerprint,c.name,c.duplicate,c.outcome,c.reason,i.telegram_id,
        EXISTS(SELECT 1 FROM web_candidate v WHERE v.fingerprint=c.fingerprint AND v.outcome='channel') AS known_channel
        FROM web_candidate c JOIN request r ON r.id=c.request_id
        LEFT JOIN web_identity i ON i.fingerprint=c.fingerprint WHERE c.outcome!='invalid_link'"""):
        source = counts(row["provider"])
        ref = row["fingerprint"]
        source["found"].add(ref)
        source["duplicates"] += bool(row["duplicate"] or row["outcome"] == "duplicate")
        if row["known_channel"] or row["reason"] in {"target_kind", "cached_telegram_channel"}:
            source["channels"].add(ref)
        if row["telegram_id"] in confirmed_ids or row["name"] in confirmed_names:
            source["confirmed"].add(row["telegram_id"] or confirmed_names[row["name"]])
    if catalog:
        for row in iter_target_catalog(catalog):
            name, group_id = row["username"], row["telegram_id"]
            if not name:
                continue
            for origin in row["origins"]:
                if origin["source"].startswith("web-"):
                    continue
                source = counts(origin["source"])
                ref = fingerprint(name)
                source["found"].add(ref)
                if group_id in confirmed_ids or name in confirmed_names:
                    source["confirmed"].add(group_id or confirmed_names[name])
    return [{"source": name, "found": len(count["found"]), "confirmed": len(count["confirmed"]),
             "channels": len(count["channels"]), "duplicates": count["duplicates"],
             "target_percent": round(100 * len(count["confirmed"]) / len(count["found"]), 2)
             if count["found"] else 0}
            for name, count in sorted(sources.items())]


def verification_stats(path, catalog=CATALOG, groups=(), *, include_sources=False, since=None):
    with closing(connect(path)) as db:
        db.execute("BEGIN")
        state = db.execute("SELECT state FROM candidate_verification WHERE id=1").fetchone()[0]
        queued = db.execute("SELECT count(*) FROM pending").fetchone()[0]
        boundary = since.isoformat() if since else None
        found, duplicates = db.execute("""SELECT count(DISTINCT coalesce(i.telegram_id,c.fingerprint)),
            coalesce(sum(c.duplicate=1 OR c.outcome='duplicate'),0)
            FROM web_candidate c JOIN request r ON r.id=c.request_id
            LEFT JOIN web_identity i ON i.fingerprint=c.fingerprint
            WHERE c.outcome!='invalid_link' AND (? IS NULL OR r.at>=?)""", (boundary, boundary)).fetchone()
        options = json.loads(db.execute("SELECT options FROM config WHERE id=1").fetchone()[0])
        target = TargetCriteria.model_validate(options["target"]) if options.get("target") is not None else None
        filters = options.get("target_filters", {})
        ready = queued
        blocked = {}
        groups_by_id = {group.id: group for group in groups}
        groups_by_name = {group.username.lower(): group for group in groups if group.username}
        groups_by_fingerprint = {fingerprint(name): group for name, group in groups_by_name.items()}
        web_stats = {"checked": 0, "confirmed": 0, "telegram_confirmed": 0, "telegram_pending": 0,
                     "saved": 0, "rate_per_minute": 0, "reasons": {}}
        web_targets = {}
        if target is not None:
            instant = now()
            findings = web_findings(db, target, filters, at=instant)
            names, audit = queue_audit(path, db, target, filters, catalog, findings)
            cached = cached_verdicts(db, instant)
            web_targets = {name: item for name, item in findings.items() if item["category"] in TARGET_GROUPS
                           and name not in groups_by_name}
            unassigned = {row[0] for row in db.execute("SELECT username FROM pending WHERE run_id IS NULL")}
            web_stats.update(checked=len(findings), confirmed=len(web_targets),
                           saved=sum(name in unassigned for name in web_targets))
            for item in findings.values():
                if item["category"] in {"rejected", "irrelevant"}:
                    reason = item["reason"]
                    web_stats["reasons"][reason] = web_stats["reasons"].get(reason, 0) + 1
            web_stats["rate_per_minute"] = db.execute("""SELECT count(*) FROM web_verification_check
                WHERE criteria=? AND checked_at>=?""",
                (target_key(target, filters), (instant - timedelta(minutes=5)).isoformat())).fetchone()[0] / 5
            for name in names:
                item = audit.get(name)
                group = groups_by_name.get(name)
                cached_reason = cached.get(fingerprint(name))
                if not cached_reason and group and recent_checked_group(group, target, options.get("verification_account"), instant, filters):
                    cached_reason = "recent_telegram_verification"
                if name in web_targets:
                    cached_reason = "confirmed_by_web"
                elif name in findings and findings[name]["category"] in {"rejected", "irrelevant"}:
                    cached_reason = findings[name]["reason"]
                reason = cached_reason or (
                    "candidate_evidence_missing" if item is None else
                    item["audit_reason"] if item["audit_category"] != "candidate" else None)
                if reason:
                    blocked[reason] = blocked.get(reason, 0) + 1
            ready -= sum(blocked.values())
            web_stats["telegram_pending"] = ready + sum(
                name not in names and name not in groups_by_name and item["audit_category"] == "candidate"
                and name in findings and findings[name]["category"] == "review" for name, item in audit.items())
        reasons = {}
        review_reasons = {}
        processed = 0
        confirmed = set()
        manual_access = set()
        processed_ids = set()
        for row in db.execute("""
            WITH latest AS (
                SELECT c.*,row_number() OVER(PARTITION BY c.fingerprint ORDER BY c.request_id DESC) AS rank
                FROM web_candidate c
                WHERE c.outcome NOT IN ('pending','duplicate','invalid_link','target_review','target_irrelevant','target_rejected')
                  AND NOT EXISTS(SELECT 1 FROM pending p
                      WHERE p.request_id=c.request_id AND p.username=c.name COLLATE NOCASE)
            )
            SELECT l.fingerprint,l.name,l.outcome,l.reason,i.telegram_id FROM latest l
            LEFT JOIN web_identity i ON i.fingerprint=l.fingerprint
            LEFT JOIN candidate_completion c ON c.request_id=l.request_id AND c.fingerprint=l.fingerprint
            WHERE l.rank=1 AND (? IS NULL OR c.checked_at>=?)
            ORDER BY l.request_id DESC
        """, (boundary, boundary)):
            group_identity = groups_by_fingerprint.get(row["fingerprint"])
            identity = row["telegram_id"] or (group_identity.id if group_identity else row["fingerprint"])
            if identity in processed_ids:
                continue
            processed_ids.add(identity)
            processed += 1
            reason = row["reason"]
            # Older checks could mark a resolved public group unavailable and omit its name from the web audit.
            historical_group = groups_by_fingerprint.get(row["fingerprint"]) if reason == "telegram_group_unavailable" else None
            if (row["outcome"] in {"open", "closed", "review", "native_resolved"} or historical_group) and reason not in {
                    "catalog_identity_conflict", "catalog_invalid_group"}:
                if target is None:
                    bucket = confirmed if row["outcome"] == "open" else manual_access
                    bucket.add(row["telegram_id"] or row["fingerprint"])
                    continue
                group = historical_group or (groups_by_id.get(row["telegram_id"]) if row["telegram_id"]
                                             else groups_by_name.get(row["name"]))
                if group and group.username:
                    category, reason = assess(checked_evidence(group), target, filters, checked=True,
                                              account_id=options.get("verification_account"))
                    if category == "confirmed":
                        confirmed.add(group.id)
                        continue
                    if category == "manual_access":
                        manual_access.add(group.id)
                        continue
                else:
                    category, reason = "review", "target_missing_evidence"
                if category == "review":
                    review_reasons[reason] = review_reasons.get(reason, 0) + 1
                    continue
            reasons[reason] = reasons.get(reason, 0) + 1
        recent = db.execute("""SELECT count(DISTINCT coalesce(i.telegram_id,c.fingerprint))
                            FROM candidate_completion c LEFT JOIN web_identity i ON i.fingerprint=c.fingerprint
                            WHERE c.checked_at>=?""",
                            ((now() - timedelta(minutes=5)).isoformat(),)).fetchone()[0]
        web_stats["telegram_confirmed"] = len(confirmed | manual_access)
        sources = None
        if include_sources:
            targets = confirmed | manual_access
            matched_names = {group.username.lower(): group.id for group in groups if group.id in targets and group.username}
            matched_names.update({name: item["fingerprint"] for name, item in web_targets.items()})
            sources = source_performance(db, catalog, targets, matched_names)
        period_web_targets = sum(not boundary or (item.get("checked_at") or "") >= boundary for item in web_targets.values())
        return {"state": state, "queued": queued, "eligible_queued": ready, "queue_blocked": blocked,
                "found": found, "duplicates": duplicates,
                "processed": processed, "confirmed": len(confirmed),
                "manual_access": len(manual_access - confirmed) + period_web_targets,
                "rejected": sum(reasons.values()), "reasons": reasons, "rate_per_minute": recent / 5,
                "unconfirmed": sum(review_reasons.values()), "review_reasons": review_reasons,
                "sources": sources, "web": web_stats}


class Options(BaseModel):
    topics: str = Field("", max_length=12000)
    countries: str = Field("", max_length=12000)
    cities: str = Field("", max_length=12000)
    professions: str = Field("", max_length=12000)
    keywords: str = Field("", max_length=500000)
    minutes: int = Field(60, ge=15, le=43200)
    verification_account: int | None = Field(None, gt=0)
    verification_accounts: list[PositiveInt] | None = None
    native_accounts: Annotated[list[PositiveInt], Field(max_length=5000)] | None = None
    bot_account: PositiveInt | None = None
    bot_accounts: list[PositiveInt] | None = Field(default=None, max_length=5000)
    # Upper bound of accounts checking candidates at once; None keeps one batch per chosen account.
    verification_concurrency: int | None = Field(None, ge=1, le=100)

    @field_validator("verification_accounts", "native_accounts", "bot_accounts")
    @classmethod
    def distinct_accounts(cls, values):
        if values is not None and len(set(values)) != len(values):
            raise ValueError("Акаунти мають бути унікальними")
        return values


class Engine(BaseModel):
    enabled: bool
    cap: int = Field(ge=1, le=2500)
    key: SecretStr | None = None
    remove: bool = False
    free_account: bool | None = None
    free_credits: int | None = Field(default=None, ge=0, le=2500, strict=True)


class ManualResults(BaseModel):
    source: Literal["teleseeker", "en_searchbot", "manual"]
    links: str = Field(max_length=1_000_000)


class BotScheduleGrant(BaseModel):
    evidence: HttpUrl
    valid_until: AwareDatetime
    actions: PositiveInt
    page_cost_ceiling: int | None = Field(default=None, ge=1, le=100)

    @field_validator("evidence")
    @classmethod
    def https_evidence(cls, value):
        if value.scheme != "https":
            raise ValueError("Потрібне HTTPS-підтвердження дозволу та квоти")
        return value


class BotStart(BaseModel):
    authorized: Literal[True]
    check_permissions: bool = False
    pages: int = Field(ge=1, le=50)
    initialization_evidence: HttpUrl | None = None
    schedule: BotScheduleGrant | None = None
    repeat: bool = False

    @field_validator("initialization_evidence")
    @classmethod
    def https_evidence(cls, value):
        if value and value.scheme != "https":
            raise ValueError("Потрібне HTTPS-посилання на підтвердження дозволу сервісу")
        return value


class HistoryStart(BaseModel):
    authorized: Literal[True]


class BotActionGrant(BaseModel):
    evidence: HttpUrl
    valid_until: AwareDatetime
    page_cost: dict[Literal["query", "filter", "next"], Annotated[int, Field(ge=0, le=100, strict=True)]] = Field(default_factory=dict)
    search_cost: dict[Literal["query", "filter", "next"], Annotated[int, Field(ge=0, le=10, strict=True)]] = Field(default_factory=dict)
    free_initialization: StrictBool = False
    free_quota_refresh: StrictBool = False

    @field_validator("evidence")
    @classmethod
    def https_evidence(cls, value):
        if value.scheme != "https":
            raise ValueError("Потрібне HTTPS-посилання на умови сервісу")
        return value


class BotSettings(BaseModel):
    user_confirmed: StrictBool
    pages: int = Field(ge=1, le=50)
    grant: BotActionGrant | None = None


def bot_settings_key(preset_id, account):
    return f"bot-settings:{preset_id}:{account}"


def bot_accounts(options):
    pool = options.get("bot_accounts")
    if pool is not None:
        return list(dict.fromkeys(pool))
    account = options.get("bot_account") or options.get("verification_account")
    return [account] if account else []


def bot_words(options):
    words = {}
    for query in queries(options):
        word = query.removeprefix("site:t.me ")[:160].strip()
        if word:
            words.setdefault(word.casefold(), word)
    return list(words.values())


# My shows daily counters, so an hour-old answer no longer proves what is left.
BOT_QUOTA_FRESH = timedelta(minutes=60)
# An unanswered My or menu request may be repeated after this pause, never within one attempt.
BOT_RESEND_AFTER = timedelta(minutes=10)
BOT_RETRY_INTERVAL = 60
BOT_QUOTA_ERRORS = {"bot_quota_exhausted", "bot_quota_refresh_required", "bot_quota_keyboard_missing",
                    "bot_reply_unrecognized"}
BOT_RETRY_ERRORS = BOT_QUOTA_ERRORS | {"bot_start_pending", "bot_start_unconfirmed"}


FREE_SUBSCRIPTION = re.compile(r"|free(?: plan)?|бесплатн\w+(?: план| тариф)?|нет|отсутствует|не ?активна")


def bot_quota_retry_at(cursor, interval):
    if (interval and cursor.get("quota_checked_at") and not cursor.get("inflight")
            and cursor.get("error") in BOT_RETRY_ERRORS):
        return datetime.fromisoformat(cursor["quota_checked_at"]) + timedelta(minutes=interval)
    return None


def bot_retry_at(run, cursor, quota, interval):
    """When a run paused by the parser itself (not by the user) may be continued automatically."""
    repeat, automatic = run.filters.get("_bot_repeat"), run.filters.get("_bot_auto")
    if not automatic:
        return bot_quota_retry_at(cursor, interval) if repeat else None
    interval = min(interval or BOT_RETRY_INTERVAL, BOT_RETRY_INTERVAL) if repeat else BOT_RETRY_INTERVAL
    if cursor.get("blocked"):
        checked = quota.get("checked_at")
        observation = quota.get("observation") or {}
        if (cursor.get("error") in BOT_QUOTA_ERRORS and not cursor.get("inflight") and checked
                and checked > cursor.get("quota_checked_at", "")
                and all(observation[key][0] < observation[key][1] for key in ("searches", "pages_viewed"))):
            return datetime.fromisoformat(checked)
        return bot_quota_retry_at(cursor, interval)
    if cursor.get("inflight") and not resumable(cursor):
        return None
    attempted = run.counters.get("dispatched_at")
    return datetime.fromisoformat(attempted) + timedelta(minutes=interval) if attempted else None


def bot_quota_stale(observation):
    received = (observation or {}).get("received_at")
    if not received:
        return False
    received = datetime.fromisoformat(received)
    return now() - (received if received.tzinfo else received.replace(tzinfo=timezone.utc)) >= BOT_QUOTA_FRESH


def pending_bot_request(state, field):
    sent = state.get(field + "_at")
    return state.get(field) if sent and now() - datetime.fromisoformat(sent) < BOT_RESEND_AFTER else None


async def duplicate_bot_session(db, account, pool):
    peers = list(await db.scalars(select(TelegramAccount).where(
        TelegramAccount.id.in_(pool), TelegramAccount.id != account.id)))
    if not peers:
        return False
    own = await asyncio.to_thread(session_authorizations, account.phone)
    if not own:
        return False
    for peer in peers:
        if own.intersection(await asyncio.to_thread(session_authorizations, peer.phone)):
            return True
    return False


def current_action_grant(settings):
    grant = settings.get("grant")
    return grant if grant and now() < datetime.fromisoformat(grant["valid_until"]) else None


def documented_action(grant, action):
    if not grant:
        return False
    if action == "start":
        return grant.get("free_initialization", False)
    if action == "next":
        return bool(grant.get("evidence"))
    return action in grant["page_cost"] and action in grant.get("search_cost", {})


def native_bot_action_allowed(settings, action):
    return action in {"start", "query", "filter", "next"} and settings.get("user_confirmed", False)


def bot_action(cursor, dialog):
    if cursor.get("done") or cursor.get("inflight"):
        return None
    return {"filter": "filter", "groups": "next"}.get(cursor.get("phase"),
            "query" if dialog.get("ready") else "start")


async def bot_cooldown(db):
    pause = await db.scalar(select(CoordinatorControl).where(
        coordinator_pause_condition(), CoordinatorControl.paused_until > now().replace(tzinfo=None),
    ))
    return pause.paused_until.replace(tzinfo=timezone.utc) if pause and pause.paused_until else None


def router(path=WEB_DB, sessions=None, *, dispatch_ready=None):
    api = APIRouter(prefix="/api/group-search/web", tags=["Parser V3"])

    async def bot_selection(account=None):
        options = (await asyncio.to_thread(status, path))["options"]
        pool = bot_accounts(options)
        if account is not None and account not in pool:
            raise HTTPException(409, "Акаунт не вибрано для Search Bot")
        return options.get("preset_id"), account or next(iter(pool), None)

    @api.get("/bot/settings")
    async def get_bot_settings(account_id: PositiveInt | None = None):
        preset, account = await bot_selection(account_id)
        values = await asyncio.to_thread(bot_cursor, path, bot_settings_key(preset, account)) if preset and account else {}
        return {"preset_id": preset, "account_id": account, "user_confirmed": False, "pages": 10, "grant": None, **values}

    @api.put("/bot/settings")
    async def save_bot_settings(data: BotSettings, account_id: PositiveInt | None = None):
        async with verification_lock(path):
            preset, account = await bot_selection(account_id)
            if not preset or not account:
                raise HTTPException(409, "Застосуйте пресет і виберіть акаунт Search Bot")
            values = data.model_dump(mode="json")
            values["updated_at"] = now().isoformat()
            values["confirmation_source"] = "operator" if data.user_confirmed else None
            await asyncio.to_thread(bot_cursor, path, bot_settings_key(preset, account), values)
        return {"preset_id": preset, "account_id": account, **values}

    @api.get("/bot")
    async def bot_status(account_id: PositiveInt | None = None):
        return await source_status(False, account_id)

    @api.get("/bot/accounts")
    async def bot_pool_status():
        if sessions is None:
            raise HTTPException(503, "Координатор недоступний")
        options = (await asyncio.to_thread(status, path))["options"]
        pool = bot_accounts(options)
        if not pool:
            return []
        async with sessions() as db:
            accounts = {row.id: row for row in await db.scalars(select(TelegramAccount).where(TelegramAccount.id.in_(pool)))}
            ready = set(await db.scalars(eligible_accounts().with_only_columns(TelegramAccount.id)
                                         .where(TelegramAccount.id.in_(pool))))
            limited = {row.subject_id: row.retry_at.replace(tzinfo=timezone.utc) for row in await db.scalars(
                select(CoordinatorRestriction).where(CoordinatorRestriction.scope == "account",
                    CoordinatorRestriction.subject_id.in_(pool), CoordinatorRestriction.recovered_at.is_(None)))}
            runs = {}
            run_ids = {account: [] for account in pool}
            for run in await db.scalars(bot_runs().where(GroupSearchRun.account_id.in_(pool)).order_by(
                    GroupSearchRun.status.in_(ACTIVE).desc(), GroupSearchRun.id.desc())):
                runs.setdefault(run.account_id, run)
                run_ids[run.account_id].append(run.id)
            today = now().astimezone(ZoneInfo("Europe/Kyiv")).replace(hour=0, minute=0, second=0, microsecond=0)
            rows = []
            for account in pool:
                run = runs.get(account)
                cursor = await asyncio.to_thread(bot_cursor, path, bot_token(run)) if run else {}
                quota = await asyncio.to_thread(bot_cursor, path, f"bot-quota:{account}")
                settings = await asyncio.to_thread(bot_cursor, path, bot_settings_key(options.get("preset_id"), account))
                rows.append({"account_id": account, "name": accounts[account].name if account in accounts else f"№{account}",
                             "state": "unavailable" if account not in ready else run.status if run else "ready",
                             "user_confirmed": bool(settings.get("user_confirmed")),
                             "position": run.position if run else 0, "queries": len(run.queries) if run else 0,
                             "page": cursor.get("page", 0), "quota": quota.get("observation"),
                             "today": await asyncio.to_thread(bot_stats, path, None, run_ids=run_ids[account],
                                                              since=today.astimezone(timezone.utc).isoformat()),
                             "all_time": await asyncio.to_thread(bot_stats, path, None, run_ids=run_ids[account]),
                             "retry_at": limited.get(account)})
            return rows

    @api.post("/bot/accounts/confirm")
    async def confirm_bot_pool():
        async with verification_lock(path):
            options = (await asyncio.to_thread(status, path))["options"]
            preset, pool = options.get("preset_id"), bot_accounts(options)
            if not preset or not pool:
                raise HTTPException(409, "Застосуйте пресет і виберіть акаунти Search Bot")
            await asyncio.to_thread(confirm_bot_accounts, path, preset, pool)
        return {"confirmed": len(pool)}

    @api.get("/bot/history")
    async def history_status(account_id: PositiveInt | None = None):
        return await source_status(True, account_id)

    async def source_status(history, account_id=None):
        if sessions is None:
            raise HTTPException(503, "Координатор недоступний")
        async with sessions() as db:
            run = await displayed_bot_run(db, history=history, account_id=account_id)
            stats = await asyncio.to_thread(bot_stats, path, run.id if run else None, HISTORY_PROVIDER if history else BOT_PROVIDER)
            totals = None if history else await asyncio.to_thread(bot_stats, path, None, BOT_PROVIDER, HISTORY_PROVIDER)
            cursor = await asyncio.to_thread(bot_cursor, path, bot_token(run, position=0 if history else None)) if run else {}
            dialog = await asyncio.to_thread(bot_cursor, path, f"bot-dialog:{run.account_id}") if run else {}
            quota_account = run.account_id if run else account_id
            quota = (await asyncio.to_thread(bot_cursor, path, f"bot-quota:{quota_account}")
                     if quota_account and not history else {})
            settings = (await asyncio.to_thread(bot_cursor, path, bot_settings_key(
                run.filters.get(AUTOMATIC_PRESET), run.account_id)) if run and not history else {})
            schedule = bot_schedule_status(run) if run and not history else None
            next_cycle_at = None
            if run and (run.filters.get("_bot_repeat") or run.filters.get("_bot_auto")):
                preset = await db.get(GroupSearchPreset, run.filters.get(AUTOMATIC_PRESET))
                interval = preset.interval_minutes if preset else None
                if run.status == "completed" and run.finished_at and interval and run.filters.get("_bot_repeat"):
                    next_cycle_at = datetime.fromisoformat(run.finished_at) + timedelta(minutes=interval)
                elif run.status == "paused" and (
                    settings.get("user_confirmed") or (current_action_grant(settings) or {}).get("free_quota_refresh")
                ):
                    next_cycle_at = bot_retry_at(run, cursor, quota, interval)
            action = bot_action(cursor, dialog)
            grant = current_action_grant(settings)
            permission = bool(native_bot_action_allowed(settings, action) or documented_action(grant, action)
                              or (schedule and schedule["confirmed"] and schedule["valid_until"] > now()))
            execution = {}
            if run and run.status == "running":
                task = await db.get(CoordinatorTask, run.task_id) if run.task_id else None
                if dispatch_ready is not None and not dispatch_ready():
                    execution["wait_reason"] = "coordinator_not_running"
                elif not await db.scalar(select(automation_allowed(allow_paused=True))):
                    execution["wait_reason"] = "automation_disabled"
                elif not await db.scalar(select(automation_allowed())):
                    execution["wait_reason"] = "coordinator_paused"
                else:
                    execution["wait_reason"] = None if task and task.status == "running" else "waiting_for_task"
                    if task and task.status == "pending" and task.available_at and task.available_at > now().replace(tzinfo=None):
                        # The step was put back by the shared Telegram request pacing; show when it resumes.
                        execution.update(wait_reason="telegram_pacing",
                                         retry_at=task.available_at.replace(tzinfo=timezone.utc))
                execution["task_state"] = task.status if task else None
            if run and not history and run.status in ACTIVE:
                retry_at = await bot_cooldown(db) or await shared_pause(db)
                if retry_at:
                    execution.update(wait_reason="telegram_cooldown", retry_at=retry_at)
                else:
                    restriction = await db.get(CoordinatorRestriction, ("account", run.account_id, ""))
                    if restriction and not restriction.recovered_at:
                        execution.update(wait_reason="account_cooldown",
                                         retry_at=restriction.retry_at.replace(tzinfo=timezone.utc))
            return {**stats, **execution, "totals": totals, "id": run.id if run else None, "state": run.status if run else "stopped",
                    "account_id": run.account_id if run else None,
                    "preset_id": run.filters.get(AUTOMATIC_PRESET) if run else None,
                    "next_action": action, "last_action_at": cursor.get("last_action_at"),
                    "user_confirmed": settings.get("user_confirmed", False),
                    "position": run.position if run else 0, "queries": len(run.queries) if run else 0,
                    "keyword": run.queries[run.position] if run and run.position < len(run.queries) else None,
                    "page": cursor.get("page", cursor.get("pages", 0)), "total_pages": cursor.get("total_pages"),
                    "messages": cursor.get("messages", 0),
                    "page_limit": run.filters.get(SEARCH_BOT) if run and not history else None,
                    "dialog_ready": bool(dialog.get("ready")),
                    "initialization_approved": bool(run and run.filters.get("_bot_initialization_evidence")),
                    "response": cursor.get("response"),
                    "quota": quota.get("observation"), "quota_checked_at": quota.get("checked_at"),
                    "quota_check_error": (quota.get("check") or {}).get("error"),
                    "error": cursor.get("error") or ("unconfirmed_action" if cursor.get("inflight") and not resumable(cursor) else None),
                    "uncertain": bool(cursor.get("inflight")),
                    "can_skip": not history and can_skip_bot_word(run, cursor),
                    "schedule": schedule, "repeat": bool(run and run.filters.get("_bot_repeat")),
                    "next_cycle_at": next_cycle_at,
                    "action_permission_confirmed": permission}

    @api.get("/bot/usernames")
    async def bot_usernames():
        from starlette.responses import Response

        if sessions is None:
            raise HTTPException(503, "Координатор недоступний")
        names, ids, historical = await asyncio.to_thread(bot_identifiers, path)
        options = (await asyncio.to_thread(status, path))["options"]
        if not options.get("target") or not (names or ids or historical):
            return Response(status_code=204)
        target = TargetCriteria.model_validate(options["target"])
        filters = options.get("target_filters", {})
        findings = await asyncio.to_thread(read_web_findings, path, target, filters)
        output = {name for name, item in findings.items()
                  if item["category"] in TARGET_GROUPS and (name in names or fingerprint(name) in historical)}
        async with sessions() as db:
            rows = await db.scalars(select(DiscoveredGroup).where(DiscoveredGroup.username.is_not(None)))
            for row in rows:
                name = row.username.lower()
                if (name not in names and row.id not in ids and fingerprint(name) not in historical
                        or username("https://t.me/" + name) != name):
                    continue
                output.discard(name)
                if assess(checked_evidence(row), target, filters, checked=True,
                          account_id=options.get("verification_account"))[0] in TARGET_GROUPS:
                    output.add(name)
        if not output:
            return Response(status_code=204)
        return Response("".join(f"@{name}\n" for name in sorted(output)), media_type="text/plain",
                        headers={"Content-Disposition": 'attachment; filename="en-searchbot-groups.txt"'})

    @api.post("/bot/start")
    async def start_bot(data: BotStart):
        options = (await asyncio.to_thread(status, path))["options"]
        pool = bot_accounts(options)
        if len(pool) <= 1:
            return await start_bot_run(data.pages, history=False, evidence=data.initialization_evidence,
                                       grant=data.schedule, check_permissions=data.check_permissions, repeat=data.repeat)
        if data.schedule or data.initialization_evidence or not data.check_permissions:
            raise HTTPException(422, "Для кількох акаунтів використовуйте збережені дозволи кожного акаунта")
        words = bot_words(options)
        if not words or any(word.startswith("/") for word in words):
            raise HTTPException(422, "Пресет не містить дозволених пошукових фраз")
        if sessions is None:
            raise HTTPException(503, "Координатор недоступний")
        async with sessions() as db:
            active_owners = set(await db.scalars(select(GroupSearchRun.account_id).where(
                func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_not(None),
                GroupSearchRun.status.in_(ACTIVE))))
            allocation_pool = []
            unavailable = {}
            for account in pool:
                try:
                    await require_bot_recipient(db, path, options.get("preset_id"), account,
                                                active_owners | set(allocation_pool))
                except HTTPException as error:
                    unavailable[account] = error.detail
                else:
                    allocation_pool.append(account)
        assignments = {account: words[index::len(allocation_pool)]
                       for index, account in enumerate(allocation_pool)}
        results = []
        for account in pool:
            if account in unavailable:
                results.append({"account_id": account, "error": unavailable[account]})
                continue
            assigned = assignments[account]
            try:
                result = await start_bot_run(data.pages, history=False, check_permissions=True, account_id=account,
                                             assigned=assigned, repeat=data.repeat, expected_selection=(options.get("preset_id"), pool))
                results.append({"account_id": account, **result})
            except HTTPException as error:
                results.append({"account_id": account, "error": error.detail})
        ids = [row["id"] for row in results if "id" in row]
        return {"id": ids[0] if ids else None, "accounts": results}

    @api.post("/bot/history/start")
    async def start_history(data: HistoryStart, account_id: PositiveInt | None = None):
        return await start_bot_run(1, history=True, account_id=account_id)

    async def start_bot_run(pages, *, history, evidence=None, grant=None, check_permissions=False,
                            account_id=None, assigned=None, repeat=False, expected_selection=None):
        if sessions is None:
            raise HTTPException(503, "Координатор недоступний")
        if history and dispatch_ready is not None and not dispatch_ready():
            raise HTTPException(409, "Диспетчер координатора зупинено. Увімкніть координатор для читання історії.")
        async with verification_lock(path):
            options = (await asyncio.to_thread(status, path))["options"]
            preset_id = options.get("preset_id")
            pool = bot_accounts(options)
            account = account_id or next(iter(pool), None)
            if account not in pool or (expected_selection and expected_selection != (preset_id, pool)):
                raise HTTPException(409, "Під час запуску змінився пресет або вибір акаунтів")
            if not preset_id or not options.get("target") or not account:
                raise HTTPException(409, "Застосуйте пресет і виберіть акаунт перевірки")
            async with sessions() as db:
                await write_transaction(db)
                eligible = await eligible_account(db, account)
                if not await db.scalar(select(automation_allowed(allow_paused=True))) or not eligible:
                    raise HTTPException(409, "Увімкніть координатор і виберіть доступний акаунт")
                active_owners = set(await db.scalars(select(GroupSearchRun.account_id).where(
                    func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_not(None),
                    GroupSearchRun.status.in_(ACTIVE))))
                try:
                    same_session = await duplicate_bot_session(db, eligible, active_owners)
                except sqlite3.Error as error:
                    raise HTTPException(409, "Не вдалося перевірити незалежність сесії Telegram") from error
                if same_session:
                    raise HTTPException(409, "Вибрані записи використовують ту саму авторизацію Telegram")
                if repeat:
                    preset = await db.get(GroupSearchPreset, preset_id)
                    if not preset or not preset.interval_minutes:
                        raise HTTPException(409, "Задайте інтервал повторення в активному пресеті")
                if not history and (retry_at := await bot_cooldown(db)):
                    local = retry_at.astimezone(ZoneInfo("Europe/Kyiv"))
                    raise HTTPException(409, f"Telegram обмежив дії до {local:%d.%m.%Y %H:%M:%S} за Києвом. Курсор бота збережено.")
                existing = await db.scalar(bot_runs(history=history).where(
                    GroupSearchRun.account_id == account, GroupSearchRun.status.in_(ACTIVE)).limit(1))
                if not existing and not history:
                    stopped = await displayed_bot_run(db, account_id=account)
                    if (stopped and stopped.status == "stopped" and not stopped.task_id
                            and stopped.position < len(stopped.queries)
                            and stopped.filters.get(AUTOMATIC_PRESET) == preset_id and stopped.account_id == account):
                        saved = await asyncio.to_thread(bot_cursor, path, bot_token(stopped))
                        if saved or stopped.position:
                            existing = stopped
                if check_permissions and not history:
                    settings = await asyncio.to_thread(bot_cursor, path, bot_settings_key(preset_id, account))
                    if not settings.get("user_confirmed"):
                        raise HTTPException(409, "Збережіть підтвердження автоматизації Search Bot")
                    document = current_action_grant(settings)
                    cursor = await asyncio.to_thread(bot_cursor, path, bot_token(existing)) if existing else {}
                    dialog = await asyncio.to_thread(bot_cursor, path, f"bot-dialog:{account}")
                    action = bot_action(cursor, dialog)
                    scheduled = bot_schedule_status(existing) if existing else None
                    # A saved page can already have an edited or newer response. The worker
                    # checks the dialog before asking for permission to perform another action.
                    can_read_saved_page = cursor.get("phase") in {"filter", "groups"} and (
                        cursor.get("message") and cursor.get("signature"))
                    if cursor.get("phase") in {"filter", "groups"} and not can_read_saved_page and not cursor.get("inflight"):
                        raise HTTPException(409, "У збереженого курсора бракує ID або підпису повідомлення")
                    if (action and not can_read_saved_page and not grant
                            and not (scheduled and scheduled["confirmed"] and scheduled["valid_until"] > now())
                            and not native_bot_action_allowed(settings, action) and not documented_action(document, action)
                            and not (document and action == "start" and documented_action(document, "query"))):
                        detail = ("Для переходу сторінки бракує чинного дозволу сервісу"
                                  if action == "next" else
                                  "Для наступної дії бракує чинних умов сервісу або підтвердженої межі витрати квоти")
                        raise HTTPException(409, detail)
                    pages = settings["pages"]
                if existing:
                    if existing.filters.get(AUTOMATIC_PRESET) != preset_id or existing.account_id != account:
                        raise HTTPException(409, "Завершіть попередній запуск бота")
                    run_id = existing.id
                    checkpoint = await asyncio.to_thread(bot_cursor, path, bot_token(existing))
                    if grant:
                        schedule = await bot_schedule_grant(db, path, existing, grant)
                        existing.filters = {**existing.filters, "_bot_schedule": schedule}
                    saved_schedule = existing.filters.get("_bot_schedule")
                    restore_schedule = bool(not history and not grant and existing.status == "paused"
                                            and saved_schedule and saved_schedule.get("page_cost_ceiling")
                                            and now() < datetime.fromisoformat(saved_schedule["valid_until"]))
                    manual = {"bot_start_unconfirmed", "bot_start_pending", "bot_manual_action",
                              "bot_initialization_permission_required"}
                    if checkpoint.get("error") in manual and not checkpoint.get("inflight"):
                        checkpoint.pop("blocked", None)
                        checkpoint.pop("error", None)
                        await asyncio.to_thread(bot_cursor, path, bot_token(existing), checkpoint)
                        if evidence:
                            existing.filters = {**existing.filters, "_bot_initialization_evidence": str(evidence)}
                            await db.commit()
                    elif resumable(checkpoint) and checkpoint.get("error") in {
                            "group_filter_missing", "group_filter_unconfirmed", "ambiguous_reply"}:
                        checkpoint.pop("blocked", None)
                        checkpoint.pop("error", None)
                        await asyncio.to_thread(bot_cursor, path, bot_token(existing), checkpoint)
                    elif ((checkpoint.get("error") == "bot_grant_expired" and (grant or check_permissions))
                          or (checkpoint.get("error") == "bot_user_confirmation_required" and check_permissions
                              and resumable(checkpoint))):
                        checkpoint.pop("blocked", None)
                        checkpoint.pop("error", None)
                        await asyncio.to_thread(bot_cursor, path, bot_token(existing), checkpoint)
                    elif checkpoint.get("error") in {*BOT_QUOTA_ERRORS, "bot_terms_required", "bot_user_confirmation_required",
                                                     "bot_action_permission_required"} and not checkpoint.get("inflight"):
                        checkpoint.pop("blocked", None)
                        checkpoint.pop("error", None)
                        await asyncio.to_thread(bot_cursor, path, bot_token(existing), checkpoint)
                    elif checkpoint.get("error") == "service_limit":
                        raise HTTPException(409, "Бот повідомив про обмеження доступу. Перевірте діалог вручну.")
                    elif checkpoint.get("blocked") or (checkpoint.get("inflight") and not resumable(checkpoint)):
                        raise HTTPException(409, "Дію не можна повторити. Пропустіть поточне слово.")
                    if check_permissions:
                        existing.filters = {**existing.filters, "_bot_use_settings": True}
                    if check_permissions and not history:
                        existing.filters = {**existing.filters, "_bot_repeat": repeat, "_bot_auto": True}
                    if restore_schedule:
                        existing.filters = {**existing.filters, "_bot_schedule": {**saved_schedule, "enabled": True}}
                    if existing.status == "stopped":
                        existing.status, existing.finished_at = "paused", None
                        await db.commit()
                    elif grant or restore_schedule or check_permissions:
                        await db.commit()
                else:
                    words = ["Історія @en_SearchBot"] if history else (
                        bot_words(options) if assigned is None else assigned)
                    if not words or any(word.startswith("/") for word in words):
                        raise HTTPException(409, "Немає незалежних фраз для цього акаунта")
                    if not history:
                        service_blocked, unresolved = await unresolved_bot_words(db, path, account)
                        if service_blocked or await db.scalar(select(account_restricted(account, now().replace(tzinfo=None)))):
                            raise HTTPException(409, "Акаунт має обмеження Telegram або Search Bot")
                        other_runs = list(await db.scalars(bot_runs().where(
                            GroupSearchRun.account_id != account, GroupSearchRun.status.in_(ACTIVE))))
                        completed = await completed_bot_words(db, path, preset_id)
                        words = [word for word in words if word.casefold() not in completed | unresolved]
                        words = await claim_bot_words(db, path, preset_id, words, other_runs,
                                                      allow_transfer=expected_selection is not None)
                        if not words:
                            raise HTTPException(409, "Фрази вже опрацьовано або закріплено за активним запуском бота")
                    run = await new_run(db, SearchOptions(
                        account_id=account, queries=words, target=TargetCriteria.model_validate(options["target"]),
                        filters=SearchFilters.model_validate(options.get("target_filters", {})),
                    ))
                    run.filters = {**run.filters, AUTOMATIC_PRESET: preset_id, SEARCH_BOT: pages}
                    if check_permissions:
                        run.filters = {**run.filters, "_bot_use_settings": True, "_bot_repeat": repeat,
                                       "_bot_auto": not history}
                    if grant:
                        run.filters = {**run.filters, "_bot_schedule": await bot_schedule_grant(db, path, run, grant)}
                    if evidence and not history:
                        run.filters = {**run.filters, "_bot_initialization_evidence": str(evidence)}
                    if history:
                        run.filters = {**run.filters, BOT_HISTORY: True}
                    run_id = run.id
                    await db.commit()
            await control_verification(sessions, run_id, "start")
        return {"id": run_id}

    @api.post("/bot/skip")
    async def skip_bot_keyword(account_id: PositiveInt | None = None):
        if sessions is None:
            raise HTTPException(503, "Координатор недоступний")
        async with verification_lock(path):
            async with sessions() as db:
                await write_transaction(db)
                run = await displayed_bot_run(db, account_id=account_id)
                if not run or run.status not in {"paused", "stopped"} or run.task_id or run.position >= len(run.queries):
                    raise HTTPException(409, "Спочатку призупиніть завдання бота")
                checkpoint = await asyncio.to_thread(bot_cursor, path, bot_token(run))
                if not can_skip_bot_word(run, checkpoint):
                    raise HTTPException(409, "Пропуск недоступний для цього стану або обмеження сервісу")
                run.status, run.finished_at = "paused", None
                run.position += 1
                add_event(db, run, "bot_keyword_skipped")
                if run.position == len(run.queries):
                    run.status, run.finished_at = "completed", now().isoformat()
                await db.commit()
        return {"ok": True}

    @api.post("/bot/refresh")
    async def refresh_bot_quota():
        """Queues a My request for every selected account; the coordinator sends it at the parser pace."""
        if sessions is None:
            raise HTTPException(503, "Координатор недоступний")
        if dispatch_ready is not None and not dispatch_ready():
            raise HTTPException(409, "Координатор зупинено, тому My не запитано. Показано збережені дані.")
        async with verification_lock(path):
            options = (await asyncio.to_thread(status, path))["options"]
            preset_id, pool = options.get("preset_id"), bot_accounts(options)
            if not preset_id or not pool:
                raise HTTPException(409, "Застосуйте пресет і виберіть акаунти Search Bot")
            async with sessions() as db:
                await write_transaction(db)
                if not await db.scalar(select(automation_allowed())):
                    raise HTTPException(409, "Автоматизацію призупинено, тому My не запитано. Показано збережені дані.")
                if retry_at := await bot_cooldown(db):
                    local = retry_at.astimezone(ZoneInfo("Europe/Kyiv"))
                    raise HTTPException(409, f"Telegram обмежив дії до {local:%d.%m.%Y %H:%M:%S} за Києвом. Показано збережені дані.")
                owners = set(await db.scalars(select(GroupSearchRun.account_id).where(
                    func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_not(None),
                    GroupSearchRun.status == "running")))
                results = []
                for account in pool:
                    checks = list(await db.scalars(bot_checks().where(
                        GroupSearchRun.account_id == account, GroupSearchRun.status.in_(ACTIVE))))
                    latest = await displayed_bot_run(db, account_id=account)
                    quota = await asyncio.to_thread(bot_cursor, path, f"bot-quota:{account}")
                    state = None
                    if any(check.status == "running" for check in checks):
                        state = "queued"
                    elif latest and latest.status == "running":
                        state = "searching"
                    elif quota.get("checked_at") and (
                            now() - datetime.fromisoformat(quota["checked_at"]) < timedelta(minutes=1)):
                        state = "fresh"
                    if state:
                        results.append({"account_id": account, "state": state})
                        continue
                    try:
                        await require_bot_recipient(db, path, preset_id, account, owners)
                    except HTTPException as error:
                        results.append({"account_id": account, "state": "error", "detail": error.detail})
                        continue
                    for check in checks:
                        check.status, check.finished_at = "stopped", now().isoformat()
                    run = await new_run(db, SearchOptions(account_id=account, queries=["Перевірка квоти @en_SearchBot"],
                                                          filters=SearchFilters()))
                    run.filters = {**run.filters, AUTOMATIC_PRESET: preset_id, SEARCH_BOT: 1, BOT_CHECK: True,
                                   "_bot_use_settings": True}
                    owners.add(account)
                    results.append({"account_id": account, "state": "queued"})
                await db.commit()
        return {"accounts": results}

    @api.post("/bot/{action}")
    async def control_bot(action: Literal["pause", "stop"]):
        return await control_bot_run(action, history=False)

    @api.post("/bot/history/{action}")
    async def control_history(action: Literal["pause", "stop"], account_id: PositiveInt | None = None):
        return await control_bot_run(action, history=True, account_id=account_id)

    async def control_bot_run(action, *, history, account_id=None):
        if sessions is None:
            raise HTTPException(503, "Координатор недоступний")
        async with verification_lock(path):
            async with sessions() as db:
                query = bot_runs(history=history).where(GroupSearchRun.status.in_(ACTIVE))
                if account_id is not None:
                    query = query.where(GroupSearchRun.account_id == account_id)
                runs = list(await db.scalars(query))
                if not history:
                    options = (await asyncio.to_thread(status, path))["options"]
                    for account in bot_accounts(options):
                        displayed = next((run for run in runs if run.account_id == account), None)
                        displayed = displayed or await displayed_bot_run(db, account_id=account)
                        if displayed:
                            displayed.filters = {**displayed.filters, "_bot_repeat": False, "_bot_auto": False}
                            if "_bot_schedule" in displayed.filters:
                                displayed.filters = {**displayed.filters, "_bot_schedule": {
                                    **displayed.filters["_bot_schedule"], "enabled": False}}
                    for check in await db.scalars(bot_checks().where(GroupSearchRun.status.in_(ACTIVE))):
                        check.status, check.finished_at = "stopped", now().isoformat()
                    await db.commit()
            for run in runs:
                await control_verification(sessions, run.id, action)
        return {"ok": True}

    @api.get("/settings")
    def settings():
        data = status(path)
        return {**data, "options": {**Options().model_dump(), **data["options"]}, "unavailable": UNAVAILABLE,
                "keyless": sorted(KEYLESS)}

    @api.put("/settings")
    async def save(data: Options):
        async with verification_lock(path):
            current = (await asyncio.to_thread(status, path))["options"]
            options = ({**current, **data.model_dump(exclude_unset=True)}
                       if current.get("preset_id") is None else dict(current))
            if {"verification_accounts", "verification_account"} & data.model_fields_set:
                pool = data.verification_accounts
                options.update(verification_accounts=pool, verification_account=(pool[0] if pool else None)
                               if pool is not None else data.verification_account)
            for key in ("native_accounts", "bot_account", "bot_accounts", "verification_concurrency"):
                if key in data.model_fields_set:
                    options[key] = getattr(data, key)
            if "bot_accounts" in data.model_fields_set and data.bot_accounts is not None:
                options["bot_account"] = next(iter(data.bot_accounts), None)
            elif "bot_account" in data.model_fields_set and "bot_accounts" not in data.model_fields_set:
                options["bot_accounts"] = None
            identifiers = set(verification_accounts(options)) | set(options.get("native_accounts") or ())
            identifiers.update(bot_accounts(options))
            if sessions:
                async with sessions() as db:
                    existing = set(await db.scalars(select(TelegramAccount.id).where(TelegramAccount.id.in_(identifiers))))
                    if existing != identifiers:
                        raise HTTPException(422, "Один або кілька акаунтів не знайдено")
                    owners = set(await db.scalars(bot_runs().with_only_columns(GroupSearchRun.account_id)
                                                  .where(GroupSearchRun.status.in_(ACTIVE))))
                    if owners - set(bot_accounts(options)):
                        raise HTTPException(409, "Залиште у виборі акаунти з активними запусками бота")
            keys = ("verification_accounts", "verification_account", "native_accounts", "bot_account", "bot_accounts")
            if preset := options.get("preset_id"):
                options["account_defaults"] = current.get("account_defaults", {key: current.get(key) for key in keys})
                options["preset_account_pools"] = {**current.get("preset_account_pools", {}),
                    str(preset): {key: options.get(key) for key in keys}}
            try:
                await asyncio.to_thread(configure, options, path)
            except ValueError as error:
                raise HTTPException(409, str(error)) from error
            await store_assignments(options)
        return {"queries": len(queries(options))}

    async def store_assignments(options):
        if not (sessions and options.get("preset_id")):
            return
        assignments = {"native": options.get("native_accounts"), "verification": verification_accounts(options),
                       "bot": bot_accounts(options)}
        async with sessions() as db:
            await db.execute(update(GroupSearchPreset).where(
                GroupSearchPreset.id == options["preset_id"],
            ).values(options=func.json_set(GroupSearchPreset.options, "$.account_assignments",
                                          func.json(json.dumps(assignments)))))
            await db.commit()

    @api.post("/preset/{preset_id}")
    async def choose_preset(preset_id: int):
        if sessions is None:
            raise HTTPException(503, "Пресети недоступні")
        async with verification_lock(path):
            async with sessions() as db:
                active_bot = await db.scalar(select(GroupSearchRun.id).where(
                    func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_not(None),
                    GroupSearchRun.status.in_(ACTIVE),
                    func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET) != preset_id,
                ).limit(1))
                if active_bot:
                    raise HTTPException(409, "Зупиніть пошук через бота перед зміною пресету")
                preset = await db.get(GroupSearchPreset, preset_id)
                if preset is None:
                    raise HTTPException(404, "Пресет не знайдено")
            current = (await asyncio.to_thread(status, path))["options"]
            next_options = preset_options(current, preset)
            keys = ("verification_accounts", "verification_account", "native_accounts", "bot_account", "bot_accounts")
            # The accounts in use are saved for this preset at once, so a refresh or restart keeps them.
            next_options["preset_account_pools"] = {**current.get("preset_account_pools", {}),
                                                    str(preset_id): {key: next_options.get(key) for key in keys}}
            next_options.setdefault("account_defaults", {key: current.get(key) for key in keys})
            try:
                await asyncio.to_thread(configure, next_options, path, selection=True)
            except ValueError as error:
                raise HTTPException(409, str(error)) from error
            await store_assignments(next_options)
        return {"queries": len(queries(next_options))}

    @api.put("/engine/{provider}")
    def engine(provider: Provider, data: Engine):
        key = data.key.get_secret_value() if data.key else None
        if (data.cap > PROVIDERS[provider][1] or provider in KEYLESS and key
                or key and (len(key) > 512 or not key.isascii() or not key.isprintable() or any(ch.isspace() for ch in key))):
            raise HTTPException(422, "Некоректний ліміт або ключ для джерела")
        try:
            engine_config(provider, data.enabled, data.cap, key, data.remove, data.free_account, path,
                          free_credits=data.free_credits)
        except ValueError as error:
            raise HTTPException(422, str(error))
        except OSError:
            raise HTTPException(503, "Не вдалося зберегти ключ у сховищі Windows")
        return {"ok": True}

    @api.get("/history")
    def requests(offset: Annotated[int, Query(ge=0)] = 0):
        return {"items": history(path, offset)}

    @api.post("/manual-results")
    def manual_results(data: ManualResults):
        links = []
        for value in data.links.split():
            link = "https://t.me/" + value[1:] if value.startswith("@") else value
            if username(link, allow_bot=True):
                links.append(link)
        if not links:
            raise HTTPException(422, "Додайте публічні посилання або @username")
        current = status(path)["options"]
        target = TargetCriteria.model_validate(current["target"]) if current.get("target") else None
        if not target:
            raise HTTPException(409, "Виберіть пресет перед імпортом")
        with closing(connect(path)) as db, db:
            request_id = db.execute("""INSERT INTO request(provider,query,at,cycle,status,count)
                VALUES(?,?,?,'manual','ok',?)""", (data.source, "", now().isoformat(), len(links))).lastrowid
            names = capture(db, request_id, links, {}, target=target, filters=current.get("target_filters", {}))
            db.executemany("INSERT OR IGNORE INTO pending(request_id,username) VALUES(?,?)",
                           ((request_id, name) for name in names))
        return {"found": len(links), "queued": len(names)}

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
        async with verification_lock(path):
            current = await asyncio.to_thread(status, path)
            caps = provider_caps(current["options"])
            if action == "start" and not any(engine["enabled"] and (caps is None or engine["id"] in caps)
                                              for engine in current["engines"]):
                raise HTTPException(409, "Увімкніть хоча б одне джерело, вибране в пресеті")
            await asyncio.to_thread(control, {"start": "running", "pause": "paused", "stop": "stopped"}[action], path)
        return {"ok": True}

    async def read_verification_stats(*, include_sources=False, period: StatisticsPeriod = "all"):
        allowed, retry_at, idle_reason = False, None, None
        account_totals = {}
        groups = []
        current = await asyncio.to_thread(verification_state, path)
        options = json.loads(current["options"])
        if sessions:
            async with sessions() as db:
                groups = list(await db.scalars(select(DiscoveredGroup).where(DiscoveredGroup.username.is_not(None))))
                allowed = await db.scalar(select(automation_allowed())) and (dispatch_ready is None or dispatch_ready())
                pause = await db.scalar(select(CoordinatorControl).where(coordinator_pause_condition()))
                totals = (await db.execute(select(
                    func.count(TelegramAccount.id).filter(TelegramAccount.status == "connected").label("connected"),
                    func.count(TelegramAccount.id).filter(
                        TelegramAccountAvailability.state.not_in(("available", "unknown")),
                    ).label("restricted"),
                ).select_from(TelegramAccount).outerjoin(TelegramAccountAvailability))).one()
                activity = dict((await db.execute(select(CoordinatorTask.status, func.count(
                    func.distinct(CoordinatorTask.account_id),
                )).where(CoordinatorTask.task_type == "group_search", CoordinatorTask.module == "verification",
                         CoordinatorTask.status.in_(("pending", "running"))).group_by(CoordinatorTask.status))).all())
                account_totals = {"connected": totals.connected, "restricted": totals.restricted,
                                  "active": activity.get("running", 0), "waiting": activity.get("pending", 0),
                                  "selected": len(verification_accounts(options)),
                                  "max_active": options.get("verification_concurrency")}
                if pause and pause.pause_reason == "rate_limit" and pause.paused_until:
                    retry_at = pause.paused_until.replace(tzinfo=timezone.utc)
                flood_until = await shared_pause(db)
                if flood_until and current["state"] == "running":
                    retry_at = max(retry_at or flood_until, flood_until)
                    idle_reason = "Спільна пауза після обмеження Telegram. Черга збережена."
                elif current["state"] == "running":
                    if pause and not retry_at:
                        idle_reason = "Координатор призупинено без визначеного часу відновлення."
                    elif not pause and not allowed:
                        idle_reason = "Увімкніть загальну автоматизацію та диспетчер координатора."
                    elif allowed:
                        identifiers = verification_accounts(options)
                        ready = set(await db.scalars(eligible_accounts().with_only_columns(TelegramAccount.id)
                                                   .where(TelegramAccount.id.in_(identifiers))))
                        runs = list(await db.scalars(select(GroupSearchRun).where(
                            GroupSearchRun.account_id.in_(identifiers), GroupSearchRun.status.in_(ACTIVE))))
                        if not ready:
                            idle_reason = "Серед вибраних акаунтів немає готових до перевірки."
                        elif not any(run.status == "running" and run.filters.get(WEB_VERIFICATION) for run in runs):
                            if ready <= await verification_reservations(db, runs, options.get("preset_id")):
                                idle_reason = "Готові акаунти зайняті або мають призупинені пошукові завдання."
                            else:
                                idle_reason = "Очікування призначення. Кандидати з попереднім призначенням очікують свого акаунта."
        data = await asyncio.to_thread(verification_stats, path, CATALOG, groups, include_sources=include_sources,
                                       since=statistics_since(period))
        rate = data["rate_per_minute"] if allowed and data["state"] == "running" and not retry_at else 0
        return {**data, "coordinator_ready": bool(allowed), "retry_at": retry_at, "rate_per_minute": rate,
                "accounts": account_totals,
                "idle_reason": idle_reason if not rate and data["eligible_queued"] else None,
                "eta_seconds": 0 if not data["eligible_queued"] else ceil(60 * data["eligible_queued"] / rate) if rate else None}

    @api.get("/verification")
    async def verification(period: StatisticsPeriod = "all"):
        return await read_verification_stats(period=period)

    @api.get("/verification/accounts")
    async def verification_account_stats(period: StatisticsPeriod = "24h", all_accounts: bool = False,
                                         pool: Literal["verification", "native"] = "verification"):
        config = await asyncio.to_thread(verification_state, path)
        options = json.loads(config["options"])
        # The parser table shows the accounts chosen for native Telegram search; verification keeps its own pool.
        identifiers = (options["native_accounts"] if pool == "native" and options.get("native_accounts") is not None
                       else verification_accounts(options))
        if not sessions:
            return []
        at = now().replace(tzinfo=None)
        since = statistics_since(period)
        activity_period = () if since is None else (CoordinatorTaskActivity.occurred_at >= since.replace(tzinfo=None),)
        async with sessions() as db:
            if all_accounts:
                identifiers = list(await db.scalars(select(TelegramAccount.id)
                                   .where(TelegramAccount.status == "connected").order_by(TelegramAccount.id)))
            if not identifiers:
                return []
            restrictions = {row.subject_id: row for row in await db.scalars(select(CoordinatorRestriction).where(
                CoordinatorRestriction.scope == "account", CoordinatorRestriction.recovered_at.is_(None),
                CoordinatorRestriction.subject_id.in_(identifiers),
            ))}
            workload = {row.account_id: row for row in (await db.execute(select(
                CoordinatorTask.account_id,
                func.count().filter(CoordinatorTask.status == "pending").label("pending"),
                func.min(CoordinatorTask.available_at).filter(CoordinatorTask.status == "pending").label("next_at"),
                func.max(CoordinatorTask.id).filter(CoordinatorTask.status == "running").label("active_id"),
                func.max(CoordinatorTask.task_type).filter(CoordinatorTask.status == "running").label("active_type"),
                func.count().filter(CoordinatorTask.status == "completed").label("completed"),
            ).where(CoordinatorTask.account_id.in_(identifiers)).group_by(CoordinatorTask.account_id))).all()}
            runs = list(await db.scalars(select(GroupSearchRun).where(
                GroupSearchRun.account_id.in_(identifiers), GroupSearchRun.status.in_(ACTIVE),
            )))
            retry_tasks = {}
            for task in await db.scalars(select(CoordinatorTask).where(
                CoordinatorTask.account_id.in_(identifiers), CoordinatorTask.available_at > at,
                CoordinatorTask.last_error.in_(("rate_limit", "flood_wait", "slow_mode")),
            ).order_by(CoordinatorTask.available_at.desc(), CoordinatorTask.id.desc())):
                retry_tasks.setdefault(task.account_id, task)
            running_ids = set(await db.scalars(select(CoordinatorTask.id).where(
                CoordinatorTask.account_id.in_(identifiers), CoordinatorTask.task_type == "group_search",
                CoordinatorTask.status == "running",
            )))
            stats = {row.account_id: row for row in (await db.execute(select(
                CoordinatorTaskActivity.account_id,
                func.count().filter(CoordinatorTaskActivity.status == "completed").label("completed"),
                func.count().filter(CoordinatorTaskActivity.error_category == "rate_limit").label("limits"),
                func.count().filter(CoordinatorTaskActivity.status == "failed").label("errors"),
            ).where(CoordinatorTaskActivity.account_id.in_(identifiers), CoordinatorTaskActivity.task_type == "group_search",
                    *activity_period)
              .group_by(CoordinatorTaskActivity.account_id))).all()}
            last_limits = dict((await db.execute(select(
                CoordinatorTaskActivity.account_id, func.max(CoordinatorTaskActivity.occurred_at),
            ).where(CoordinatorTaskActivity.account_id.in_(identifiers),
                    CoordinatorTaskActivity.task_type == "group_search",
                    CoordinatorTaskActivity.error_category == "rate_limit")
              .group_by(CoordinatorTaskActivity.account_id))).all())
            request_period = () if since is None else (GroupSearchEvent.at >= since.isoformat(),)
            requests = dict((await db.execute(select(GroupSearchRun.account_id, func.count()).join(
                GroupSearchEvent, GroupSearchEvent.run_id == GroupSearchRun.id,
            ).where(GroupSearchRun.account_id.in_(identifiers), GroupSearchEvent.category == "query_completed",
                    *request_period).group_by(GroupSearchRun.account_id))).all())
            entries = func.json_each(GroupSearchRun.counters, "$.query_metrics").table_valued("value")
            fields = ("found", "duplicates", "target_confirmed", "target_manual_access", "target_irrelevant", "target_rejected")
            metrics_period = () if since is None else (func.json_extract(entries.c.value, "$.at") >= since.isoformat(),)
            measured = {row.account_id: row for row in (await db.execute(select(
                GroupSearchRun.account_id, func.count().label("measured_requests"),
                *(func.sum(func.json_extract(entries.c.value, "$." + field)).label(field) for field in fields),
            ).select_from(GroupSearchRun).join(entries, true()).where(GroupSearchRun.account_id.in_(identifiers),
                                                                      *metrics_period)
             .group_by(GroupSearchRun.account_id))).all()}
            ready_ids = set(await db.scalars(eligible_accounts().with_only_columns(TelegramAccount.id)
                                           .where(TelegramAccount.id.in_(identifiers))))
            states = {row.id: row for row in (await db.execute(select(
                TelegramAccount.id, TelegramAccount.name, TelegramAccount.status, TelegramAccount.enabled,
                TelegramAccountAvailability.state, TelegramAccountAvailability.checked_at,
            ).select_from(TelegramAccount).outerjoin(TelegramAccountAvailability)
                .where(TelegramAccount.id.in_(identifiers)))).all()}
            runs_by_account = {}
            for run in runs:
                runs_by_account.setdefault(run.account_id, []).append(run)
            paused_ids = [run.id for run in runs if run.status == "paused"]
            last_event_ids = select(func.max(GroupSearchEvent.id)).where(
                GroupSearchEvent.run_id.in_(paused_ids)).group_by(GroupSearchEvent.run_id)
            last_events = {row.run_id: row for row in await db.scalars(
                select(GroupSearchEvent).where(GroupSearchEvent.id.in_(last_event_ids))
            )} if paused_ids else {}
            selected = set(verification_accounts(options))
            limit = options.get("verification_concurrency") or len(selected)
            verifying = sum(1 for run in runs if run.status == "running" and run.account_id in selected
                            and run.filters.get(WEB_VERIFICATION))
            results = []
            for account in identifiers:
                assigned = runs_by_account.get(account, ())
                ready = account in ready_ids
                restriction = restrictions.get(account)
                retry_task = retry_tasks.get(account)
                retry = restriction.retry_at if restriction else retry_task.available_at if retry_task else None
                load = workload.get(account)
                counts = stats.get(account)
                metrics = measured.get(account)
                state = states.get(account)
                current = next((run for run in assigned if run.task_id in running_ids), None)
                task_kind = ("bot_history" if current.filters.get(BOT_HISTORY)
                             else "bot_search" if current.filters.get(SEARCH_BOT)
                             else "verification" if current.filters.get(WEB_VERIFICATION)
                             else "native_search") if current else None
                paused = assigned and all(run.status == "paused" for run in assigned)
                event = last_events.get(max(run.id for run in assigned)) if paused else None
                failure = max(assigned, key=lambda run: run.id).counters.get("last_failure") if paused else None
                reason = {
                    "permanent": ("Пошук зупинився через невідновлювану помилку завдання." if failure
                                  else "Пошук зупинився. Попередня версія зберегла категорію помилки без типу винятку."),
                    "rate_limit": "Пошук призупинено після обмеження Telegram.",
                    "unauthorized": "Потрібно повторно авторизувати акаунт Telegram.",
                    "account_unavailable": "Перевірте доступність і стан авторизації акаунта.",
                }.get(event.category if event else None, "Пошукове завдання призупинено.")
                if pool == "verification" and ready and not retry and not assigned:
                    # Why a chosen account takes no candidates right now.
                    reason = (None if account not in selected
                              else "Досягнуто максимум одночасно активних акаунтів." if verifying >= limit
                              else "Очікує нових кандидатів або запуску перевірки.")
                    paused = bool(reason)
                next_at = load.next_at if load else None
                results.append({"id": account, "state": "disabled" if state and not state.enabled
                                else "rate_limit" if retry else "unavailable" if not ready
                                else "running" if load and load.active_id
                                else "waiting" if any(run.status == "running" for run in assigned)
                                else "paused" if assigned else "ready",
                                "assigned": sum(len(run.queries) - run.position for run in assigned),
                                "completed": counts.completed if counts else 0, "limits": counts.limits if counts else 0,
                                "errors": counts.errors if counts else 0,
                                "completed_queries": requests.get(account, 0),
                                "measured_queries": metrics.measured_requests if metrics else 0,
                                "found_groups": metrics.found if metrics else None,
                                "target_groups": metrics.target_confirmed + metrics.target_manual_access if metrics else None,
                                "confirmed_groups": metrics.target_confirmed if metrics else None,
                                "manual_groups": metrics.target_manual_access if metrics else None,
                                "selected": account in selected,
                                "next_operation_at": (max(next_at, at) if next_at else None) and
                                max(next_at, at).replace(tzinfo=timezone.utc),
                                "rejected_groups": metrics.target_irrelevant + metrics.target_rejected if metrics else None,
                                "duplicate_groups": metrics.duplicates if metrics else None,
                                "last_failure_type": failure["type"] if failure else None,
                                "name": state.name if state else None,
                                "authorization": state.status if state else None,
                                "availability": state.state if state else None,
                                "task_kind": task_kind,
                                "active_task_id": load.active_id if load else None,
                                "active_task_type": load.active_type if load else None,
                                "pending_tasks": load.pending if load else 0,
                                "completed_tasks": load.completed if load else 0,
                                "restriction_reason": (restriction.reason if restriction else
                                                       retry_task.last_error if retry_task else None),
                                "recovery_pending": bool(restriction and restriction.retry_at <= at),
                                "retry_at": retry.replace(tzinfo=timezone.utc) if retry else None,
                                "last_limited_at": last_limits[account].replace(tzinfo=timezone.utc)
                                if account in last_limits else None,
                                "idle_reason": reason if ready and not retry and paused else None,
                                "last_event_at": event.at if event else None})
            return results

    @api.get("/verification/sources")
    async def verification_sources():
        return (await read_verification_stats(include_sources=True))["sources"]

    @api.post("/verification/{action}")
    async def change_verification(action: VerificationAction):
        async with verification_lock(path):
            current = await asyncio.to_thread(verification_state, path)
            batches = await asyncio.to_thread(verification_batches, path, current)
            source, target = {
                "start": ("stopped", "running"), "resume": ("paused", "running"),
                "pause": ("running", "paused"), "stop": (current["state"], "stopped"),
            }[action]
            if current["state"] != source:
                raise HTTPException(409, "Дія недоступна в поточному стані перевірки")
            if target == "running":
                if sessions is None:
                    raise HTTPException(503, "Координатор недоступний")
                async with sessions() as db:
                    if not await db.scalar(select(automation_allowed(allow_paused=True))):
                        raise HTTPException(409, "Увімкніть загальну автоматизацію для перевірки кандидатів")
                    accounts = verification_accounts(json.loads(current["options"]))
                    if not await db.scalar(eligible_accounts().where(TelegramAccount.id.in_(accounts)).limit(1)):
                        raise HTTPException(409, "Виберіть доступний акаунт для підтвердження груп у налаштуваннях вебпошуку")
            if sessions:
                for run_id, started_at in batches:
                    async with sessions() as db:
                        run = await db.get(GroupSearchRun, run_id)
                    if run and (not started_at or run.started_at == started_at):
                        await control_verification(sessions, run_id, "start" if action == "resume" else action)
                    if action == "stop" and run and (not started_at or run.started_at == started_at):
                        await reconcile_batch(sessions, path, CATALOG, run_id, started_at,
                                              pause_all=False, legacy=run_id == current["run_id"])
            await asyncio.to_thread(verification_state, path, target)
        return {"ok": True}

    return api


def bot_runs(*, history=False):
    marker = func.json_extract(GroupSearchRun.filters, "$." + BOT_HISTORY)
    return select(GroupSearchRun).where(
        func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_not(None),
        marker.is_not(None) if history else marker.is_(None),
        func.json_extract(GroupSearchRun.filters, "$." + BOT_CHECK).is_(None),
    )


def bot_checks():
    return select(GroupSearchRun).where(func.json_extract(GroupSearchRun.filters, "$." + BOT_CHECK).is_not(None))


async def bot_schedule_grant(db, path, run, grant):
    preset = await db.get(GroupSearchPreset, run.filters[AUTOMATIC_PRESET])
    ready = await asyncio.to_thread(bot_cursor, path, f"bot-dialog:{run.account_id}")
    actions = len(run.queries) * (run.filters[SEARCH_BOT] + 1)
    if not preset or not preset.interval_minutes or not ready.get("ready"):
        raise HTTPException(409, "Для розкладу потрібні інтервал пресету та готовий діалог із ботом")
    if grant.valid_until <= now():
        raise HTTPException(422, "Строк підтвердженої квоти вже минув")
    grant_id = fingerprint(json.dumps([str(grant.evidence), grant.valid_until.astimezone(timezone.utc).isoformat(),
                                      grant.actions], ensure_ascii=False))
    prior = await db.scalar(bot_runs().where(
        func.json_extract(GroupSearchRun.filters, "$._bot_schedule.id") == grant_id,
    ).order_by(GroupSearchRun.id.desc()).limit(1))
    if prior and (prior.account_id != run.account_id or prior.filters[AUTOMATIC_PRESET] != run.filters[AUTOMATIC_PRESET]):
        raise HTTPException(409, "Цю квоту вже закріплено за іншим пресетом або акаунтом")
    if prior and prior.id == run.id:
        return {**prior.filters["_bot_schedule"], "enabled": True, "page_cost_ceiling": grant.page_cost_ceiling}
    remaining = prior.filters["_bot_schedule"]["remaining"] if prior else grant.actions
    if remaining < actions:
        raise HTTPException(422, f"Підтверджена квота має бути чинною та покривати до {actions} дій за цикл")
    return {"id": grant_id, "enabled": True, "valid_until": grant.valid_until.isoformat(), "remaining": remaining - actions,
            "interval": preset.interval_minutes, "evidence": str(grant.evidence),
            "page_cost_ceiling": grant.page_cost_ceiling}


def bot_schedule_status(run):
    schedule = run.filters.get("_bot_schedule")
    if not schedule:
        return None
    valid_until = datetime.fromisoformat(schedule["valid_until"])
    next_at = datetime.fromisoformat(run.finished_at) + timedelta(minutes=schedule["interval"]) if (
        run.status == "completed" and run.finished_at) else None
    funded = schedule["remaining"] >= len(run.queries) * (run.filters[SEARCH_BOT] + 1)
    confirmed = bool(schedule.get("page_cost_ceiling"))
    return {"enabled": schedule["enabled"], "valid_until": valid_until,
            "remaining": schedule["remaining"], "funded": funded, "confirmed": confirmed,
            "next_at": next_at if confirmed and funded and schedule["enabled"] and next_at and next_at < valid_until else None}


async def schedule_bot_run(sessions, path):
    options = (await asyncio.to_thread(status, path))["options"]
    pool = bot_accounts(options)
    if not pool:
        return
    await schedule_documented_bot_runs(sessions, path, options, pool)
    if len(pool) == 1:
        await schedule_legacy_bot_run(sessions, path)


async def schedule_documented_bot_runs(sessions, path, options, pool):
    preset_id = options.get("preset_id")
    if not preset_id or not options.get("target"):
        return
    words = bot_words(options)
    async with sessions() as db:
        waiting = await db.scalar(bot_runs().where(
            GroupSearchRun.account_id.in_(pool), GroupSearchRun.status.in_(("paused", "completed")),
            or_(func.json_extract(GroupSearchRun.filters, "$._bot_repeat").is_(True),
                and_(GroupSearchRun.status == "paused",
                     func.json_extract(GroupSearchRun.filters, "$._bot_auto").is_(True))),
            func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET) == preset_id,
        ).with_only_columns(GroupSearchRun.id).limit(1))
        if waiting is None:
            return
        await db.rollback()
        await write_transaction(db)
        if not await db.scalar(select(automation_allowed())) or await bot_cooldown(db):
            return
        preset = await db.get(GroupSearchPreset, preset_id)
        if not preset:
            return
        active_owners = set(await db.scalars(select(GroupSearchRun.account_id).where(
            func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_not(None),
            GroupSearchRun.status.in_(ACTIVE))))
        for index, account in enumerate(pool):
            latest = await displayed_bot_run(db, account_id=account)
            assigned = words[index::len(pool)]
            if (not latest or latest.status not in {"paused", "completed"} or latest.task_id
                    or latest.filters.get(AUTOMATIC_PRESET) != preset_id):
                continue
            # An unfinished search continues with its own phrases; a new cycle needs the current preset phrases.
            unfinished = latest.status == "paused" and latest.filters.get("_bot_auto") and latest.position < len(latest.queries)
            if not unfinished and (not latest.filters.get("_bot_repeat") or not preset.interval_minutes
                                   or not assigned or latest.queries != assigned):
                continue
            settings = await asyncio.to_thread(bot_cursor, path, bot_settings_key(preset_id, account))
            if not settings.get("user_confirmed"):
                continue
            grant = current_action_grant(settings)
            checkpoint = await asyncio.to_thread(bot_cursor, path, bot_token(latest))
            if latest.status == "paused":
                quota = await asyncio.to_thread(bot_cursor, path, f"bot-quota:{account}")
                due_at = bot_retry_at(latest, checkpoint, quota, preset.interval_minutes)
                action = {"filter": "filter", "groups": "next"}.get(checkpoint.get("phase"), "query")
                may_refresh = native_bot_action_allowed(settings, action) or (
                    documented_action(grant, action) and grant.get("free_quota_refresh"))
                if not due_at or not may_refresh:
                    continue
            elif latest.finished_at and (native_bot_action_allowed(settings, "query") or documented_action(grant, "query")):
                due_at = datetime.fromisoformat(latest.finished_at) + timedelta(minutes=preset.interval_minutes)
            else:
                continue
            if due_at > now():
                continue
            eligible = await eligible_account(db, account)
            if not eligible:
                continue
            try:
                if await duplicate_bot_session(db, eligible, active_owners):
                    continue
            except sqlite3.Error:
                continue
            blocked, unresolved = await unresolved_bot_words(db, path, account)
            # For an unfinished search run_bot_page checks the current phrase, including its own pending action.
            if blocked or not unfinished and unresolved.intersection(word.casefold() for word in assigned):
                continue
            if latest.status == "paused":
                latest.status = "running"
                latest.counters = {**latest.counters, "bot_quota_retry": checkpoint.get("quota_checked_at")}
                add_event(db, latest, "running")
                active_owners.add(account)
                continue
            other_runs = list(await db.scalars(bot_runs().where(
                GroupSearchRun.account_id != account, GroupSearchRun.status.in_(ACTIVE))))
            if await claim_bot_words(db, path, preset_id, assigned, other_runs, allow_transfer=False) != assigned:
                continue
            run = await new_run(db, SearchOptions(account_id=account, queries=assigned,
                                target=TargetCriteria.model_validate(options["target"]),
                                filters=SearchFilters.model_validate(options.get("target_filters", {}))))
            run.filters = {**run.filters, AUTOMATIC_PRESET: preset_id, SEARCH_BOT: settings["pages"],
                           "_bot_use_settings": True, "_bot_repeat": True, "_bot_auto": True}
            active_owners.add(account)
        await db.commit()


async def schedule_legacy_bot_run(sessions, path):
    async with sessions() as db:
        latest = await displayed_bot_run(db)
        if not latest or latest.status != "completed":
            return
        timing = bot_schedule_status(latest)
        if not timing or not timing["enabled"] or not timing["funded"] or not timing["confirmed"] or now() >= timing["valid_until"]:
            return
        await db.rollback()
        options = (await asyncio.to_thread(status, path))["options"]
        await write_transaction(db)
        latest = await displayed_bot_run(db)
        if not latest or latest.status != "completed":
            return
        timing = bot_schedule_status(latest)
        if (not timing or not timing["enabled"] or not timing["funded"] or not timing["confirmed"] or now() >= timing["valid_until"]
                or not await db.scalar(select(automation_allowed()))
                or not await eligible_account(db, latest.account_id)
                or options.get("preset_id") != latest.filters[AUTOMATIC_PRESET]
                or bot_accounts(options) != [latest.account_id]):
            return
        current_words = list(dict.fromkeys(query.removeprefix("site:t.me ")[:160].strip() for query in queries(options)))
        if current_words != latest.queries:
            return
        preset = await db.get(GroupSearchPreset, options["preset_id"])
        if not preset or not preset.interval_minutes:
            return
        due_at = datetime.fromisoformat(latest.finished_at) + timedelta(minutes=preset.interval_minutes)
        if due_at > now():
            return
        ready = await asyncio.to_thread(bot_cursor, path, f"bot-dialog:{latest.account_id}")
        if not ready.get("ready"):
            return
        if latest.filters.get("_bot_use_settings"):
            settings = await asyncio.to_thread(bot_cursor, path, bot_settings_key(options["preset_id"], latest.account_id))
            if not settings.get("user_confirmed"):
                return
        blocked, unresolved = await unresolved_bot_words(db, path)
        if blocked or unresolved.intersection(word.casefold() for word in current_words):
            return
        grant = {**latest.filters["_bot_schedule"], "interval": preset.interval_minutes, "remaining": timing["remaining"] -
                 len(current_words) * (latest.filters[SEARCH_BOT] + 1)}
        run = await new_run(db, SearchOptions(account_id=latest.account_id, queries=current_words,
                            target=TargetCriteria.model_validate(options["target"]),
                            filters=SearchFilters.model_validate(options.get("target_filters", {}))))
        run.filters = {**run.filters, AUTOMATIC_PRESET: latest.filters[AUTOMATIC_PRESET],
                       SEARCH_BOT: latest.filters[SEARCH_BOT], "_bot_schedule": grant}
        if latest.filters.get("_bot_use_settings"):
            run.filters = {**run.filters, "_bot_use_settings": True}
        await db.commit()


async def displayed_bot_run(db, *, history=False, account_id=None):
    query = bot_runs(history=history)
    if account_id is not None:
        query = query.where(GroupSearchRun.account_id == account_id)
    if not history:
        query = query.order_by(GroupSearchRun.status.in_(ACTIVE).desc())
    return await db.scalar(query.order_by(GroupSearchRun.id.desc()).limit(1))


def can_skip_bot_word(run, cursor):
    return bool(run and run.status in {"paused", "stopped"} and not run.task_id
                and run.position < len(run.queries) and cursor.get("error") not in {"service_limit", "telegram_flood_wait"}
                and (cursor.get("inflight") or cursor.get("error")))


def confirm_bot_accounts(path, preset, pool):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for account in pool:
            token = bot_settings_key(preset, account)
            row = db.execute("SELECT state FROM bot_search_cursor WHERE token=?", (token,)).fetchone()
            settings = json.loads(row[0]) if row else {"pages": 10, "grant": None}
            settings.update(user_confirmed=True, confirmation_source="operator", updated_at=now().isoformat())
            db.execute("INSERT OR REPLACE INTO bot_search_cursor VALUES(?,?)", (token, json.dumps(settings)))


def bot_stats(path, run_id, provider=BOT_PROVIDER, additional_provider=None, *, run_ids=None, since=None):
    scope = ["r.provider IN (?,?)", "r.cycle LIKE ?"]
    params = [provider, additional_provider, "bot:%" if run_id is None else f"bot:{run_id}:%"]
    if run_ids is not None:
        scope.append("EXISTS (SELECT 1 FROM json_each(?) j WHERE r.cycle LIKE 'bot:' || j.value || ':%')")
        params.append(json.dumps(run_ids))
    if since:
        scope.append("r.at >= ?")
        params.append(since)
    with closing(connect(path)) as db:
        row = db.execute(f"""SELECT count(DISTINCT c.fingerprint),
            count(DISTINCT CASE WHEN c.duplicate=0 AND (c.added=1 OR EXISTS (
                SELECT 1 FROM web_target_decision d WHERE d.request_id=c.request_id
                AND d.fingerprint=c.fingerprint AND d.category='candidate')) THEN c.fingerprint END),
            coalesce(sum(c.duplicate),0), count(DISTINCT p.username)
            FROM request r JOIN web_candidate c ON c.request_id=r.id
            LEFT JOIN pending p ON p.request_id=r.id AND p.username=c.name COLLATE NOCASE
            WHERE {" AND ".join(scope)}""", params).fetchone()
        phrases = 0 if run_ids is None else db.execute("""SELECT count(*) FROM bot_search_cursor c
            WHERE json_extract(c.state,'$.done') AND EXISTS (
                SELECT 1 FROM json_each(?) j WHERE c.token LIKE 'bot:' || j.value || ':%')
            AND (? IS NULL OR json_extract(c.state,'$.last_action_at') >= ?)""",
            (json.dumps(run_ids), since, since)).fetchone()[0]
    return {**dict(zip(("found", "new_groups", "duplicates", "queued"), row)), "phrases": phrases}


def bot_identifiers(path):
    with closing(connect(path)) as db:
        rows = db.execute("""SELECT c.name,i.telegram_id,c.fingerprint,c.reason FROM request r JOIN web_candidate c ON c.request_id=r.id
            LEFT JOIN web_identity i ON i.fingerprint=c.fingerprint WHERE r.provider IN (?,?)""",
                          (BOT_PROVIDER, HISTORY_PROVIDER)).fetchall()
    return ({row["name"] for row in rows if row["name"]},
            {row["telegram_id"] for row in rows if row["telegram_id"] is not None},
            {row["fingerprint"] for row in rows if row["reason"] == "telegram_group_unavailable"})


def bot_cursor(path, token, state=None):
    with closing(connect(path)) as db, db:
        if state is not None:
            db.execute("INSERT OR REPLACE INTO bot_search_cursor VALUES(?,?)", (token, json.dumps(state)))
        row = db.execute("SELECT state FROM bot_search_cursor WHERE token=?", (token,)).fetchone()
        return json.loads(row[0]) if row else {}


def record_bot_quota(path, token, observation, *, ceiling=None, action=None, search_ceiling=None,
                     live_page_balance=False, bounds=None, validate_only=False, checkpoint=None, operation=None):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM bot_search_cursor WHERE token=?", (token,)).fetchone()
        state = json.loads(row[0]) if row else {}
        costs = state.setdefault("observed_costs", {})
        if legacy := state.pop("next_cost", None):
            costs.setdefault("inline_next", legacy)
        if legacy := state.pop("next_sample", None):
            state.setdefault("cost_sample", {**legacy, "operation": "inline_next"})
        previous = state.get("observation", {})
        if observation["message_id"] > previous.get("message_id", 0):
            estimates = state.pop("local_spend", None)
            learned_spend = state.pop("learned_spend", False)
            sample = state.pop("cost_sample", None)
            if previous:
                counters = ("searches", "pages_viewed")
                deltas = [observation[key][0] - previous[key][0] for key in counters]
                same_limits = all(observation[key][1] == previous[key][1] for key in counters)
                if same_limits and min(deltas) >= 0:
                    if estimates is not None and (
                        (learned_spend and deltas != estimates)
                        or any(actual > bound for actual, bound in zip(deltas, estimates))
                    ):
                        state["local_cost_conflict"] = True
                        costs.clear()
                    if (sample and sample.get("confirmed") and sample["my"] == previous["message_id"]
                            and estimates is None and any(deltas)):
                        key = sample["operation"]
                        learned = costs.get(key, {})
                        costs[key] = {"cost": deltas, "count": (
                            learned.get("count", 0) + 1 if learned.get("cost") == deltas else 1)}
                        if costs[key]["count"] >= 2:
                            state.pop("local_cost_conflict", None)
                else:
                    costs.clear()
            state["observation"] = observation
            state["checked_at"] = now().isoformat()
            state.pop("check", None)
        if observation["message_id"] > state.get("refresh_after", observation["message_id"]):
            state.pop("refresh_after", None)
            state.pop("refresh_after_at", None)
        if action:
            reused = observation["message_id"] <= state.get("reserved_after", 0)
            spend = state.get("local_spend")
            learned = costs.get(operation, {})
            learned_bounds = bounds is None and learned.get("count", 0) >= 2
            if learned_bounds:
                bounds = learned["cost"]
            measured = bounds is not None and not state.get("local_cost_conflict")
            if observation != state.get("observation") or (reused and (not measured or spend is None)):
                raise BotProtocolError("bot_quota_refresh_required")
            searches, search_limit = observation["searches"]
            pages, page_limit = observation["pages_viewed"]
            subscription = observation.get("subscription", "").casefold()
            if ((not live_page_balance and search_ceiling is None and (search_limit, page_limit) != (10, 100))
                    or not FREE_SUBSCRIPTION.fullmatch(subscription)):
                raise BotProtocolError("bot_action_permission_required")
            if reused:
                searches += spend[0]
                pages += spend[1]
                if ((bounds[0] and searches + bounds[0] >= search_limit)
                        or (bounds[1] and pages + bounds[1] >= page_limit)):
                    raise BotProtocolError("bot_quota_refresh_required")
            if measured:
                sufficient = searches + bounds[0] <= search_limit and pages + bounds[1] <= page_limit
            elif live_page_balance:
                # The service accounts for the callback. Require positive capacity without
                # assigning a local cost to the button.
                sufficient = pages < page_limit and (action != "query" or searches < search_limit)
            else:
                search_ceiling = int(action == "query") if search_ceiling is None else search_ceiling
                sufficient = search_limit - searches >= search_ceiling and page_limit - pages >= ceiling
            if not sufficient:
                raise BotProtocolError("bot_quota_exhausted")
            if not validate_only:
                state["reserved_after"] = observation["message_id"]
                state.pop("cost_sample", None)
                state.pop("dialog_result", None)
                if measured:
                    prior = spend if reused else (0, 0)
                    state["local_spend"] = [prior[0] + bounds[0], prior[1] + bounds[1]]
                    state["learned_spend"] = learned_bounds or (reused and state.get("learned_spend", False))
                else:
                    state.pop("local_spend", None)
                    state.pop("learned_spend", None)
                    if operation and checkpoint:
                        state["cost_sample"] = {"token": checkpoint[0], "my": observation["message_id"],
                                                "operation": operation}
        db.execute("INSERT OR REPLACE INTO bot_search_cursor VALUES(?,?)", (token, json.dumps(state)))
        if checkpoint:
            db.execute("INSERT OR REPLACE INTO bot_search_cursor VALUES(?,?)",
                       (checkpoint[0], json.dumps(checkpoint[1])))


def confirm_bot_quota_sample(path, quota_token, token, cursor=None):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM bot_search_cursor WHERE token=?", (quota_token,)).fetchone()
        state = json.loads(row[0]) if row else {}
        sample = state.get("cost_sample")
        if sample and sample["token"] == token:
            sample["confirmed"] = True
        if cursor and cursor.get("message") and cursor.get("signature"):
            state["dialog_result"] = {"id": cursor["message"], "signature": cursor["signature"]}
        db.execute("UPDATE bot_search_cursor SET state=? WHERE token=?", (json.dumps(state), quota_token))


def invalidate_bot_local_quota(path, quota_token):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM bot_search_cursor WHERE token=?", (quota_token,)).fetchone()
        if not row:
            return
        state = json.loads(row[0])
        for field in ("local_spend", "learned_spend", "cost_sample", "next_sample", "dialog_result"):
            state.pop(field, None)
        if observation := state.get("observation"):
            state["reserved_after"] = observation["message_id"]
        db.execute("UPDATE bot_search_cursor SET state=? WHERE token=?", (json.dumps(state), quota_token))


def reserve_quota_refresh(path, token, message_id, *, rejected=False, field="refresh_after", renew=False):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM bot_search_cursor WHERE token=?", (token,)).fetchone()
        state = json.loads(row[0]) if row else {}
        observed_id = state.get("observation", {}).get("message_id", 0)
        if rejected:
            if state.get(field) != message_id:
                return False
            state.pop(field)
            state.pop(field + "_at", None)
        elif pending_bot_request(state, field) is not None or (
                field == "refresh_after" and not renew and observed_id >= message_id
                and (observed_id > message_id or observed_id > state.get("reserved_after", 0))):
            return False
        else:
            state[field] = message_id
            state[field + "_at"] = now().isoformat()
        db.execute("INSERT OR REPLACE INTO bot_search_cursor VALUES(?,?)", (token, json.dumps(state)))
        return True


def save_bot_keyboard(path, token, keyboard):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM bot_search_cursor WHERE token=?", (token,)).fetchone()
        state = json.loads(row[0]) if row else {}
        if keyboard["through"] < state.get("keyboard", {}).get("through", 0):
            return
        state["keyboard"] = keyboard
        if keyboard.get("my") and keyboard.get("message_id", 0) > state.get("menu_after", keyboard["through"]):
            state.pop("menu_after", None)
            state.pop("menu_after_at", None)
        db.execute("INSERT OR REPLACE INTO bot_search_cursor VALUES(?,?)", (token, json.dumps(state)))


def save_bot_check(path, token, error):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM bot_search_cursor WHERE token=?", (token,)).fetchone()
        state = {**(json.loads(row[0]) if row else {}), "check": {"at": now().isoformat(), "error": error}}
        db.execute("INSERT OR REPLACE INTO bot_search_cursor VALUES(?,?)", (token, json.dumps(state)))


async def request_bot_quota(client, peer, path, token, can_continue, *, restore, newer_than=0, renew=False):
    """Sends My once and stores the counters the bot reports."""
    previous = await asyncio.to_thread(bot_cursor, path, token)

    async def reserve(checkpoint, *, rejected=False):
        return await asyncio.to_thread(reserve_quota_refresh, path, token, checkpoint, rejected=rejected, renew=renew)

    async def save_keyboard(keyboard):
        await asyncio.to_thread(save_bot_keyboard, path, token, keyboard)

    async def reserve_menu(checkpoint, *, rejected=False):
        return await asyncio.to_thread(reserve_quota_refresh, path, token, checkpoint, rejected=rejected,
                                       field="menu_after")

    observation = await refresh_quota(
        client, peer, reserve, can_continue, pending_after=pending_bot_request(previous, "refresh_after"),
        keyboard_state=previous.get("keyboard"), save_keyboard=save_keyboard,
        # /start can reset an active result. Only recover the menu between phrases.
        restore_menu=reserve_menu if restore else None,
        menu_pending_after=pending_bot_request(previous, "menu_after"),
        newer_than=max(newer_than, previous.get("reserved_after", 0)))
    await asyncio.to_thread(record_bot_quota, path, token, observation)
    return observation


async def prepare_bot_dialog(client, peer, path, account_id, can_continue, *, permitted, authorize_action=None):
    token = f"bot-dialog:{account_id}"

    async def save(state):
        if state.get("start_reserved"):
            state = {**state, "start_reserved_at": now().isoformat()}
        await asyncio.to_thread(bot_cursor, path, token, state)

    state = await asyncio.to_thread(bot_cursor, path, token)
    if state.get("start_reserved") and permitted:
        sent = state.get("start_reserved_at")
        if not sent or now() - datetime.fromisoformat(sent) >= timedelta(minutes=BOT_RETRY_INTERVAL):
            state = {}
    await prepare_dialog(client, peer, state, save, can_continue, permitted=permitted, authorize_action=authorize_action)


async def authorize_bot_action(client, peer, action, path, token, grant, *, can_continue=None,
                               native_action=False, defer_reservation=False, quota_operation=None):
    if native_action and action == "start":
        return
    live_page_balance = native_action or (action == "next" and bool(
        grant and grant.get("evidence") and "page_cost" in grant))
    ceiling = None
    search_ceiling = None
    if not live_page_balance and grant and "page_cost" in grant:
        if action == "start" and grant.get("free_initialization"):
            return
        ceiling = grant["page_cost"].get(action)
        search_ceiling = grant.get("search_cost", {}).get(action)
        if search_ceiling is None and not live_page_balance:
            raise BotProtocolError("bot_action_permission_required")
    elif not live_page_balance:
        ceiling = (grant or {}).get("page_cost_ceiling")
    if ceiling is None and not live_page_balance:
        raise BotProtocolError("bot_action_permission_required")
    bounds = None
    if grant and action in grant.get("page_cost", {}) and action in grant.get("search_cost", {}):
        bounds = (grant["search_cost"][action], grant["page_cost"][action])
    latest = await client.get_messages(peer, limit=1)
    observation = my_quota(latest[0]) if latest else None
    if latest and not observation and service_limited(latest[0]):
        raise BotProtocolError("service_limit")
    if observation:
        await asyncio.to_thread(record_bot_quota, path, token, observation)
    if not live_page_balance and ceiling == 0 and search_ceiling == 0:
        return
    previous = await asyncio.to_thread(bot_cursor, path, token)
    if not observation and latest and not latest[0].out:
        result = previous.get("dialog_result", {})
        if latest[0].id == result.get("id") and signature(latest[0]) == result.get("signature"):
            observation = previous.get("observation")
    quota_args = {"ceiling": ceiling, "action": action, "search_ceiling": search_ceiling,
                  "live_page_balance": live_page_balance, "bounds": bounds,
                  "operation": quota_operation if native_action else None}
    can_refresh = can_continue and (native_action or (grant or {}).get("free_quota_refresh"))
    stale = bool(can_refresh and bot_quota_stale(observation))
    if observation and not stale:
        try:
            await asyncio.to_thread(record_bot_quota, path, token, observation,
                                    validate_only=defer_reservation, **quota_args)
            return (observation, quota_args) if defer_reservation else None
        except BotProtocolError as error:
            if str(error) != "bot_quota_refresh_required":
                raise
    if can_refresh and (stale or not observation or observation["message_id"] <= previous.get("reserved_after", 0)):
        observation = await request_bot_quota(
            client, peer, path, token, can_continue, restore=native_action and action == "query",
            newer_than=observation["message_id"] if stale else 0, renew=stale)
    if not observation:
        raise BotProtocolError("bot_quota_refresh_required")
    await asyncio.to_thread(record_bot_quota, path, token, observation,
                            validate_only=defer_reservation, **quota_args)
    return (observation, quota_args) if defer_reservation else None


def store_bot_page(path, catalog, token, keyword, links, cursor, target, filters, provider=BOT_PROVIDER):
    names = {username(item["url"]) for item in links}
    known = known_candidates(catalog, names - {None}, now())
    with closing(connect(path)) as db, db:
        if links:
            request_id = db.execute("""INSERT INTO request(provider,query,at,cycle,status,count)
                VALUES(?,?,?,?,'ok',?)""", (provider, keyword, now().isoformat(), token, len(names))).lastrowid
            candidates = capture(db, request_id, links, known, target=target, filters=filters, verify_unclassified=True)
            db.executemany("INSERT OR IGNORE INTO pending(request_id,username) VALUES(?,?)",
                           ((request_id, name) for name in candidates))
        db.execute("INSERT OR REPLACE INTO bot_search_cursor VALUES(?,?)", (token, json.dumps(cursor)))


def bot_token(run, *, position=None):
    return f"bot:{run.id}:{run.started_at}:{run.position if position is None else position}"


def bot_run_checkpoints(path, prefix):
    with closing(connect(path)) as db:
        return {int(row[0][len(prefix):]): json.loads(row[1]) for row in db.execute(
            "SELECT token,state FROM bot_search_cursor WHERE token LIKE ?", (prefix + "%",))}


async def claim_bot_words(db, path, preset_id, words, other_runs, *, allow_transfer):
    """Reserve new work inside the same core SQLite write transaction as new_run."""
    wanted = {word.casefold() for word in words}
    claims = {}
    for source in other_runs:
        positions = [(index, word.casefold()) for index, word in enumerate(source.queries)
                     if index >= source.position and word.casefold() in wanted]
        if not positions:
            continue
        transferable = allow_transfer and source.filters.get(AUTOMATIC_PRESET) == preset_id and not source.filters.get(
            "_bot_schedule")
        protected = len(source.queries)
        if transferable and not await db.scalar(select(account_restricted(
                source.account_id, now().replace(tzinfo=None)))):
            prefix = bot_token(source, position=0).rsplit(":", 1)[0] + ":"
            checkpoints = await asyncio.to_thread(bot_run_checkpoints, path, prefix)
            limited = {"service_limit", "telegram_flood_wait", "bot_quota_exhausted"}
            current = checkpoints.get(source.position, {})
            if (current.get("error") not in limited
                    and not any(state.get("error") == "service_limit" for state in checkpoints.values())):
                # The worker may hold the current cursor outside its transaction. An
                # existing later checkpoint also pins all earlier indices.
                protected = max(source.position, max(checkpoints, default=-1)) + 1
        for index, word in positions:
            claims.setdefault(word, []).append((source, index, index >= protected))
    transfers = {}
    chosen = []
    for word in words:
        owners = claims.get(word.casefold(), [])
        if not owners:
            chosen.append(word)
        elif len(owners) == 1 and owners[0][2]:
            source, index, _ = owners[0]
            transfers.setdefault(source, set()).add(index)
            chosen.append(word)
    for source, indices in transfers.items():
        source.queries = [word for index, word in enumerate(source.queries) if index not in indices]
    return chosen


async def require_bot_recipient(db, path, preset_id, account, owners):
    eligible = await eligible_account(db, account)
    if not eligible:
        raise HTTPException(409, "Акаунт недоступний")
    if await db.scalar(select(account_restricted(account, now().replace(tzinfo=None)))):
        raise HTTPException(409, "Акаунт має обмеження Telegram або Search Bot")
    service_blocked, _ = await unresolved_bot_words(db, path, account)
    if service_blocked:
        raise HTTPException(409, "Акаунт має обмеження Telegram або Search Bot")
    try:
        shared = await duplicate_bot_session(db, eligible, owners)
    except sqlite3.Error as error:
        raise HTTPException(409, "Не вдалося перевірити незалежність сесії Telegram") from error
    if shared:
        raise HTTPException(409, "Вибрані записи використовують ту саму авторизацію Telegram")
    settings = await asyncio.to_thread(bot_cursor, path, bot_settings_key(preset_id, account))
    if not settings.get("user_confirmed"):
        raise HTTPException(409, "Збережіть підтвердження автоматизації Search Bot")


def unresolved_bot_cursors(path):
    with closing(connect(path)) as db:
        return dict(db.execute("""SELECT token, json_extract(state,'$.error') FROM bot_search_cursor
            WHERE json_extract(state,'$.inflight') OR json_extract(state,'$.error')='service_limit'"""))


async def unresolved_bot_words(db, path, account_id=None):
    cursors = await asyncio.to_thread(unresolved_bot_cursors, path)
    runs = await db.scalars(bot_runs())
    words = set()
    service_blocked = False
    for run in runs:
        for position, word in enumerate(run.queries):
            token = bot_token(run, position=position)
            if token in cursors:
                if cursors[token] == "service_limit" and (account_id is None or account_id == run.account_id):
                    service_blocked = True
                words.add(word.casefold())
    return service_blocked, words


def completed_bot_tokens(path):
    with closing(connect(path)) as db:
        return {row[0] for row in db.execute("""SELECT token FROM bot_search_cursor
            WHERE token LIKE 'bot:%' AND json_extract(state,'$.done')""")}


async def completed_bot_words(db, path, preset_id):
    tokens = await asyncio.to_thread(completed_bot_tokens, path)
    if not tokens:
        return set()
    runs = await db.scalars(bot_runs().where(
        func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET) == preset_id))
    return {word.casefold() for run in runs for position, word in enumerate(run.queries)
            if bot_token(run, position=position) in tokens}


async def run_bot_check(db, task_id, run, phone, *, path=None):
    """«Оновити стан»: reads the current My counters without searching or changing the saved search."""
    path = path or WEB_DB
    run_id, account_id = run.id, run.account_id
    quota_token = f"bot-quota:{account_id}"
    settings_token = bot_settings_key(run.filters.get(AUTOMATIC_PRESET), account_id)
    search = await displayed_bot_run(db, account_id=account_id)
    cursor = await asyncio.to_thread(bot_cursor, path, bot_token(search)) if search else {}
    result_open = bool(cursor.get("phase") or cursor.get("inflight")) and not cursor.get("done")
    await db.rollback()

    async def can_continue():
        active = await db.scalar(select(GroupSearchRun.id).where(
            GroupSearchRun.id == run_id, GroupSearchRun.task_id == task_id,
            GroupSearchRun.status == "running", automation_allowed(),
        ))
        await db.rollback()
        if active and not (await asyncio.to_thread(bot_cursor, path, settings_token)).get("user_confirmed"):
            raise BotProtocolError("bot_user_confirmation_required")
        return active is not None

    async def prepare(client, peer):
        if not result_open:
            await prepare_bot_dialog(client, peer, path, account_id, can_continue, permitted=True)

    async def request(client, peer):
        saved = (await asyncio.to_thread(bot_cursor, path, quota_token)).get("observation") or {}
        await request_bot_quota(client, peer, path, quota_token, can_continue, restore=not result_open,
                                newer_than=saved.get("message_id", 0), renew=True)

    failure = None
    try:
        if not await can_continue():
            return
        await check_quota(phone, prepare, request)
    except GroupSearchInterrupted:
        return
    except ParserCoolingDown:
        raise
    except BotProtocolError as error:
        await asyncio.to_thread(save_bot_check, path, quota_token, str(error))
    except Exception as error:
        if getattr(error, "category", None) == "rate_limit":
            raise
        await asyncio.to_thread(save_bot_check, path, quota_token,
                                "reply_timeout" if isinstance(error, TimeoutError) else type(error).__name__)
        failure = error
    await write_transaction(db)
    current = await db.get(GroupSearchRun, run_id)
    if current.status == "running" and current.task_id == task_id:
        current.task_id, current.position = None, len(current.queries)
        current.status, current.finished_at = "completed", now().isoformat()
    await db.commit()
    if failure:
        raise failure


async def run_bot_page(db, task_id, run, phone, target, filters, *, path=None, catalog=None):
    if run.filters.get(BOT_CHECK):
        return await run_bot_check(db, task_id, run, phone, path=path)
    path, catalog = path or WEB_DB, catalog or CATALOG
    run_id, account_id, position, keyword = run.id, run.account_id, run.position, run.queries[run.position]
    maximum = run.filters[SEARCH_BOT]
    history = run.filters.get(BOT_HISTORY)
    token = bot_token(run)
    quota_token = f"bot-quota:{run.account_id}"
    initialization_permitted = bool(run.filters.get("_bot_initialization_evidence"))
    grant = run.filters.get("_bot_schedule")
    use_settings = run.filters.get("_bot_use_settings", False)
    quota_retry = run.counters.get("bot_quota_retry")
    settings_token = bot_settings_key(run.filters.get(AUTOMATIC_PRESET), run.account_id)
    quota_plan = None
    quota_committed = False
    await db.rollback()

    async def can_continue():
        active = await db.scalar(select(GroupSearchRun.id).where(
            GroupSearchRun.id == run_id, GroupSearchRun.task_id == task_id,
            GroupSearchRun.status == "running", automation_allowed(),
        ))
        await db.rollback()
        if active and use_settings:
            current = await asyncio.to_thread(bot_cursor, path, settings_token)
            if not current.get("user_confirmed"):
                raise BotProtocolError("bot_user_confirmation_required")
        return active is not None

    async def reserve(state):
        nonlocal quota_plan, quota_committed
        if quota_plan is not None:
            observation, quota_args = quota_plan
            await asyncio.to_thread(record_bot_quota, path, quota_token, observation,
                                    checkpoint=(token, state), **quota_args)
            quota_plan = None
            quota_committed = True
            return
        await asyncio.to_thread(bot_cursor, path, token, state)

    async def observe_quota(observation):
        await asyncio.to_thread(record_bot_quota, path, quota_token, observation)

    async def authorize_action(client, peer, action, *, quota_operation=None):
        nonlocal quota_plan
        document = None
        if use_settings:
            current = await asyncio.to_thread(bot_cursor, path, settings_token)
            if not current.get("user_confirmed"):
                raise BotProtocolError("bot_user_confirmation_required")
            document = current_action_grant(current)
            if native_bot_action_allowed(current, action):
                quota_plan = await authorize_bot_action(client, peer, action, path, quota_token, document,
                                                       can_continue=can_continue, native_action=True,
                                                       defer_reservation=action != "start", quota_operation=quota_operation)
                return
        if documented_action(document, action):
            async def document_is_current():
                if not await can_continue():
                    return False
                current = await asyncio.to_thread(bot_cursor, path, settings_token)
                if current_action_grant(current) != document or not current.get("user_confirmed"):
                    raise BotProtocolError("bot_action_permission_required")
                return True

            quota_plan = await authorize_bot_action(client, peer, action, path, quota_token, document,
                                                   can_continue=document_is_current,
                                                   defer_reservation=action != "start")
            if not await document_is_current():
                raise GroupSearchInterrupted()
        else:
            if grant and now() >= datetime.fromisoformat(grant["valid_until"]):
                raise BotProtocolError("bot_grant_expired")
            quota_plan = await authorize_bot_action(client, peer, action, path, quota_token, grant,
                                                   defer_reservation=action != "start")

    async def prepare(client, peer):
        current = await asyncio.to_thread(bot_cursor, path, settings_token) if use_settings else {}
        document = current_action_grant(current)
        await prepare_bot_dialog(client, peer, path, account_id, can_continue,
                                 permitted=(initialization_permitted or native_bot_action_allowed(current, "start")
                                            or bool(document and document["free_initialization"])),
                                 authorize_action=authorize_action)

    cursor = await asyncio.to_thread(bot_cursor, path, token)
    previous_pages = cursor.get("pages", 0)
    previous_inflight = bool(cursor.get("inflight"))
    if quota_retry and quota_retry == cursor.get("quota_checked_at") and bot_quota_retry_at(cursor, 1):
        cursor.pop("blocked", None)
        cursor.pop("error", None)
    if not cursor.get("done"):
        history_step = "history_read"
        try:
            if cursor.get("blocked"):
                raise BotProtocolError(cursor["error"])
            if history:
                links, cursor = await read_history_batch(phone, cursor, can_continue)
            else:
                if not cursor.get("inflight"):
                    service_blocked, unresolved = await unresolved_bot_words(db, path, account_id)
                    await db.rollback()
                    if not cursor.get("phase") and (service_blocked or keyword.casefold() in unresolved):
                        raise BotProtocolError("service_limit" if service_blocked else "previous_unconfirmed_action")
                links, cursor = await search_page(phone, keyword, cursor, reserve, can_continue, prepare=prepare,
                                                  authorize_action=authorize_action, observe_quota=observe_quota)
            if not history and cursor["pages"] >= maximum and not cursor["done"]:
                cursor.pop("blocked", None)
                cursor.pop("error", None)
                cursor.update(done=True, limited=True)
            history_step = "history_store"
            if not history:
                cursor["last_action_at"] = now().isoformat()
            await asyncio.to_thread(store_bot_page, path, catalog, token, keyword, links, cursor, target, filters,
                                    HISTORY_PROVIDER if history else BOT_PROVIDER)
            if not history and cursor.get("message"):
                if cursor.get("pages", 0) <= previous_pages + 1 and (quota_committed or previous_inflight):
                    await asyncio.to_thread(confirm_bot_quota_sample, path, quota_token, token, cursor)
                else:
                    await asyncio.to_thread(invalidate_bot_local_quota, path, quota_token)
            if cursor.get("blocked"):
                raise BotProtocolError(cursor["error"])
        except GroupSearchInterrupted:
            return
        except ParserCoolingDown:
            raise
        except Exception as error:
            code = str(error) if isinstance(error, BotProtocolError) else (
                "telegram_flood_wait" if getattr(error, "category", None) == "rate_limit" else
                "reply_timeout" if isinstance(error, TimeoutError) else type(error).__name__)
            if history and code != "telegram_flood_wait":
                code = f"{history_step}:{type(error).__name__}"
            try:
                checkpoint = await asyncio.to_thread(bot_cursor, path, token)
                if code in BOT_RETRY_ERRORS:
                    checkpoint["quota_checked_at"] = now().isoformat()
                await reserve({**checkpoint, "error": code, "blocked": isinstance(error, BotProtocolError)})
            except Exception:
                logging.getLogger(__name__).warning("Причина збою @en_SearchBot не збережена в SQLite (%s)", code)
            raise
    await write_transaction(db)
    current = await db.get(GroupSearchRun, run_id)
    if current.status != "running" or current.task_id != task_id:
        return
    current.task_id = None
    if "bot_quota_retry" in current.counters:
        current.counters = {key: value for key, value in current.counters.items() if key != "bot_quota_retry"}
    if cursor.get("done"):
        current.position += 1
        add_event(db, current, "bot_page_limit" if cursor.get("limited") else "query_completed")
    if current.position == len(current.queries):
        current.status, current.finished_at = "completed", now().isoformat()
    await db.commit()


def pending(path, catalog=None, options=None, *, checked=(), limit=10):
    target = TargetCriteria.model_validate(options["target"]) if options and options.get("target") is not None else None
    eligible = None
    with closing(connect(path)) as db, db:
        cache = cached_verdicts(db, now())
        if target:
            filters = options.get("target_filters", {})
            findings = web_findings(db, target, filters)
            sufficiently_checked = {name for name, item in findings.items()
                                    if item["category"] in {*TARGET_GROUPS, "irrelevant", "rejected"}}
            _, audit = queue_audit(path, db, target, filters, catalog, findings)
            eligible = {name: item["request_id"] for name, item in audit.items()
                        if item["audit_category"] == "candidate" and name not in checked
                        and name not in sufficiently_checked and fingerprint(name) not in cache}
            # Reconsider stored decisions when the selected preset changes.
            db.executemany("""INSERT OR IGNORE INTO pending(request_id,username)
                SELECT c.request_id,c.name FROM web_candidate c WHERE c.request_id=? AND c.name=?
                AND c.outcome IN ('target_review','target_irrelevant','target_rejected','duplicate')
                AND NOT EXISTS (SELECT 1 FROM pending p WHERE p.username=c.name COLLATE NOCASE)""",
                           ((request_id, name) for name, request_id in eligible.items()))
        elif catalog is not None:
            names = [row[0] for row in db.execute("SELECT username FROM pending WHERE run_id IS NULL")]
            instant = now()
            for index in range(0, len(names), 500):
                batch = names[index:index + 500]
                known = known_candidates(catalog, batch, instant)
                for name in batch:
                    reason = known.get(name) or cache.get(fingerprint(name))
                    if not reason:
                        continue
                    entry = db.execute("DELETE FROM pending WHERE username=? COLLATE NOCASE AND run_id IS NULL RETURNING request_id",
                                       (name,)).fetchone()
                    if entry:
                        db.execute("""UPDATE web_candidate SET outcome='duplicate',reason=?,duplicate=1
                                    WHERE request_id=? AND fingerprint=?""", (reason, entry[0], fingerprint(name)))
        ordered = [row[0] for row in db.execute("""
            WITH first_seen AS (
                SELECT p.username,r.provider,min(p.request_id) AS first_id FROM pending p
                JOIN request r ON r.id=p.request_id WHERE p.run_id IS NULL GROUP BY p.username,r.provider
            ), ranked AS (
                SELECT username,first_id,row_number() OVER(PARTITION BY provider ORDER BY first_id,username) AS turn
                FROM first_seen
            ) SELECT username FROM ranked GROUP BY username ORDER BY min(turn),min(first_id),username
        """) if row[0] not in checked and (eligible is None or row[0] in eligible)]
        if target:
            ordered.sort(key=lambda name: -audit[name]["priority_score"])
        return ordered[:limit]


def inventory_candidates(catalog, target, filters, checked, limit=10):
    return [row["username"] for row in iter_target_catalog(catalog)
            if row["username"] not in checked and assess(row, target, filters)[0] == "candidate"][:limit]


def record_active_errors(path, run_id, failures):
    with closing(connect(path)) as db, db:
        db.executemany("""UPDATE web_candidate SET outcome='verification_error',reason=?
            WHERE fingerprint=? AND request_id IN (SELECT request_id FROM pending WHERE run_id=? AND username=?)""",
                       ((reason, fingerprint(name), run_id, name) for name, reason in failures.items()))


def release_batch(db, run_id):
    db.execute("UPDATE pending SET run_id=NULL WHERE run_id=?", (run_id,))
    db.execute("DELETE FROM verification_batch WHERE run_id=?", (run_id,))
    if db.execute("UPDATE config SET run_id=NULL WHERE run_id=?", (run_id,)).rowcount:
        db.execute("UPDATE candidate_verification SET run_started_at=NULL WHERE id=1")


def apply_checks(path, catalog, run_id, verified, outcomes=None, *, finished=True, partial=False):
    with closing(connect(path)) as db:
        rows = db.execute("""SELECT pending.*, request.provider, request.at FROM pending
                             JOIN request ON request.id=pending.request_id WHERE pending.run_id=? ORDER BY request.id""",
                          (run_id,)).fetchall()
        for row in rows:
            if partial and row["username"] not in outcomes:
                continue
            snapshot = verified.get(row["username"])
            outcome = (outcomes or {}).get(row["username"], {})
            classification = outcome.get("outcome", "review" if snapshot else "unknown")
            if classification == "web_resolved":
                if outcome.get("reason") == "recent_telegram_verification":
                    with db:
                        key = fingerprint(row["username"])
                        db.execute("DELETE FROM pending WHERE run_id=? AND request_id=? AND username=?",
                                   (run_id, row["request_id"], row["username"]))
                        db.execute("""UPDATE web_candidate SET outcome='native_resolved',reason=?
                            WHERE request_id=? AND fingerprint=?""", (outcome["reason"], row["request_id"], key))
                        db.execute("INSERT OR IGNORE INTO candidate_completion VALUES(?,?,?)",
                                   (row["request_id"], key, now().isoformat()))
                continue
            reason = outcome.get("reason", "legacy_public_group" if snapshot else "legacy_no_verdict")
            duplicate = False
            if snapshot:
                name, _, _, terms = PROVIDERS.get(row["provider"], (row["provider"], None, None, "https://t.me/"))
                details = ("web-" + row["provider"], terms,
                           "provider-terms" if row["provider"] in PROVIDERS else "manual", name)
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
                if snapshot and outcome.get("new_target"):
                    db.execute("""INSERT OR IGNORE INTO confirmed_discovery(preset_id,telegram_id,request_id)
                        SELECT preset_id,?,request_id FROM web_request_preset WHERE request_id=?""",
                               (snapshot["telegram_id"], row["request_id"]))
                db.execute("""UPDATE web_candidate SET outcome=?,reason=?,added=?,duplicate=max(duplicate,?),
                    name=CASE WHEN ? IN ('bot_profile','unknown','unavailable') THEN NULL ELSE name END
                    WHERE request_id=? AND fingerprint=?""",
                           (classification, reason, imported["new"], int(duplicate), classification,
                            row["request_id"], fingerprint(row["username"])))
                db.execute("INSERT OR IGNORE INTO candidate_completion VALUES(?,?,?)",
                           (row["request_id"], fingerprint(row["username"]), now().isoformat()))
        if finished:
            with db:
                release_batch(db, run_id)


def verification_batches(path, config):
    with closing(connect(path)) as db:
        batches = [(row["run_id"], row["started_at"]) for row in db.execute("SELECT * FROM verification_batch")]
    if config["run_id"]:
        batches.insert(0, (config["run_id"], config["run_started_at"]))
    return batches


async def reconcile_batch(sessions, path, catalog, run_id, started_at, *, pause_all, legacy):
    def release_missing_batch():
        with closing(connect(path)) as local, local:
            release_batch(local, run_id)

    def remember_legacy_owners(account_id, queries):
        with closing(connect(path)) as local, local:
            local.executemany("INSERT OR IGNORE INTO verification_owner VALUES(?,?)",
                              ((query[1:].lower(), account_id) for query in queries if query.startswith("@")))

    async with sessions() as db:
        run = await db.get(GroupSearchRun, run_id)
        if not run or started_at and run.started_at != started_at:
            await asyncio.to_thread(release_missing_batch)
            return
        if run.account_id and legacy:
            await asyncio.to_thread(remember_legacy_owners, run.account_id, run.queries)
        if run.status in ACTIVE:
            failures = {}
            for position, candidate in enumerate(run.queries):
                result = run.counters.get("candidate_outcomes", {}).get(str(position), {})
                if result.get("outcome") == "verification_error":
                    failures[candidate.removeprefix("@").lower()] = result["reason"]
            if failures:
                await asyncio.to_thread(record_active_errors, path, run_id, failures)
        if run.status == "paused" and pause_all:
            await asyncio.to_thread(verification_state, path, "paused")
        completed = run.status == "completed"
        finished = run.status not in ACTIVE
        names = [name.removeprefix("@").lower() for name in (run.queries if completed else run.queries[:run.position])]
        if not names and not finished:
            return
        raw_outcomes = run.counters.get("candidate_outcomes", {})
        outcomes = {name: raw_outcomes[str(pos)] for pos, name in enumerate(names) if str(pos) in raw_outcomes}
        legacy_names = [name for name in names if name not in outcomes]
        matches = await db.scalars(select(DiscoveredGroup).where(
            func.lower(DiscoveredGroup.username).in_(legacy_names),
            DiscoveredGroup.checked_at >= run.started_at,
            DiscoveredGroup.checked_at <= (run.finished_at or now().isoformat()),
            DiscoveredGroup.kind.in_(("group", "supergroup")), DiscoveredGroup.status != "unavailable",
            func.json_extract(DiscoveredGroup.metadata_json, "$.checked_account_id") == run.account_id,
        )) if legacy_names else ()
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
    await asyncio.to_thread(apply_checks, path, catalog, run_id, verified, outcomes,
                            finished=finished, partial=not completed)


def release_owners(path, accounts):
    with closing(connect(path)) as db, db:
        db.executemany("DELETE FROM verification_owner WHERE account_id=?", ((account,) for account in accounts))


async def release_deselected(sessions, path, accounts):
    """Accounts removed from the verification choice stop their batches; the unchecked names
    return to the queue. Names they owned are freed for the chosen accounts, except while the
    removed account is under a Telegram restriction: deselecting must not move work around a FloodWait."""
    async with sessions() as db:
        orphaned = list(await db.scalars(select(GroupSearchRun.id).where(
            GroupSearchRun.status.in_(ACTIVE), GroupSearchRun.account_id.not_in(accounts),
            func.json_extract(GroupSearchRun.filters, "$." + WEB_VERIFICATION).is_(True),
        )))
        owners = await asyncio.to_thread(verification_owners, path)
        stale = {owner for owner in owners.values() if owner not in accounts}
        instant = now().replace(tzinfo=None)
        limited = set(await db.scalars(select(TelegramAccount.id).where(
            TelegramAccount.id.in_(stale), account_restricted(TelegramAccount.id, instant),
        ))) | set(await db.scalars(select(CoordinatorTask.account_id).where(
            CoordinatorTask.account_id.in_(stale), CoordinatorTask.available_at > instant,
            CoordinatorTask.last_error.in_(("rate_limit", "flood_wait", "slow_mode")),
        ))) if stale else set()
    for run_id in orphaned:
        await control_verification(sessions, run_id, "stop")
    if stale - limited:
        await asyncio.to_thread(release_owners, path, stale - limited)


async def reconcile(sessions, path, catalog, *, batch_limit=10):
    config = await asyncio.to_thread(verification_state, path)
    options = json.loads(config["options"])
    accounts = verification_accounts(options)
    if accounts:
        await release_deselected(sessions, path, accounts)
    batches = await asyncio.to_thread(verification_batches, path, config)
    for run_id, started_at in batches:
        await reconcile_batch(sessions, path, catalog, run_id, started_at,
                              pause_all=len(accounts) == 1 and run_id == config["run_id"] and config["state"] == "running",
                              legacy=run_id == config["run_id"])
    target = TargetCriteria.model_validate(options["target"]) if options.get("target") is not None else None
    criteria = options.get("target_filters", {})
    if target and options.get("preset_id"):
        await reconcile_native(sessions, path, options, target, criteria)
    if config["state"] != "running" or (config["run_id"] and len(accounts) == 1):
        return
    kinds = [kind for kind in criteria.get("kinds", ["group", "supergroup"]) if kind != "channel"]
    if not accounts or not kinds:
        return
    limit = batch_limit if batch_limit is not None else len(accounts)
    if options.get("verification_concurrency"):
        limit = min(limit, options["verification_concurrency"])
    if batch_limit is None:
        # A running pool owns these batches, including batches paused during an earlier interruption.
        async with sessions() as db:
            waiting = await db.scalars(select(GroupSearchRun).where(
                GroupSearchRun.id.in_([run_id for run_id, _ in batches]),
                GroupSearchRun.account_id.in_(accounts), GroupSearchRun.status == "paused",
                func.json_extract(GroupSearchRun.filters, "$." + WEB_VERIFICATION).is_(True),
                automation_allowed(),
            ))
            batch_starts = dict(batches)
            resumable_batches = [(run.id, run.account_id) for run in waiting
                                 if batch_starts[run.id] == run.started_at]
            ready = await rank_parser_accounts(db, [account for _, account in resumable_batches], ())
            active = await db.scalar(select(func.count()).select_from(GroupSearchRun).where(
                GroupSearchRun.status == "running", GroupSearchRun.account_id.in_(accounts),
                func.json_extract(GroupSearchRun.filters, "$." + WEB_VERIFICATION).is_(True),
            ))
        for run_id, account in resumable_batches:
            if account in ready and active < limit:
                await control_verification(sessions, run_id, "start")
                active += 1
    async with sessions() as db:
        if not await db.scalar(select(automation_allowed())):
            return
        runs = list(await db.scalars(select(GroupSearchRun).where(GroupSearchRun.status.in_(ACTIVE))))
        running_accounts = {run.account_id for run in runs if run.account_id in accounts
                            and run.status == "running" and run.filters.get(WEB_VERIFICATION)}
        ready_running = list(await db.scalars(eligible_accounts().with_only_columns(TelegramAccount.id).where(
            TelegramAccount.id.in_(running_accounts),
            ~account_restricted(TelegramAccount.id, now().replace(tzinfo=None)),
        ))) if running_accounts else []
        slots = limit - len(ready_running)
        if slots <= 0:
            return
        blocked = await verification_reservations(db, runs, options.get("preset_id"))
        available = await rank_parser_accounts(db, accounts, runs, blocked)
        if not available:
            return
        checked = {query[1:].lower() for run in runs if run.status == "running" or run.filters.get(WEB_VERIFICATION)
                   for query in run.queries if query.startswith("@")}
        if target:
            instant = now()
            recent = await db.scalars(select(DiscoveredGroup).where(
                DiscoveredGroup.username.is_not(None), DiscoveredGroup.checked_at >= (instant - timedelta(days=7)).isoformat(),
            ))
            checked.update(group.username.lower() for group in recent if recent_checked_group(
                group, target, options.get("verification_account"), instant, criteria,
            ))
        owners = await asyncio.to_thread(verification_owners, path)
        excluded = checked | {name for name, owner in owners.items() if owner not in available}
        names = await asyncio.to_thread(pending, path, catalog, options, checked=excluded, limit=None)
        catalog_names = await asyncio.to_thread(inventory_candidates, catalog, target, criteria,
                                                excluded | set(names), None) if target else []
        if catalog_names:
            catalog_set = set(catalog_names)
            discovered = await db.scalars(select(func.lower(DiscoveredGroup.username))
                                          .where(DiscoveredGroup.username.is_not(None)))
            catalog_set.difference_update(discovered)
            historical = await db.scalars(select(GroupSearchRun).where(
                func.json_extract(GroupSearchRun.filters, "$.target").is_not(None),
            )) if catalog_set else ()
            catalog_set.difference_update(query[1:].lower() for run in historical
                            for position, query in enumerate(run.queries[:run.position])
                            if query.startswith("@") and (result := run.counters.get("candidate_outcomes", {}).get(str(position)))
                            and result.get("outcome") != "web_resolved")
            if catalog_set:
                findings = await asyncio.to_thread(read_web_findings, path, target, criteria)
                catalog_set.difference_update(name for name, item in findings.items()
                                              if item["category"] in {*TARGET_GROUPS, "irrelevant", "rejected"})
                fresh_catalog = (name for name in catalog_names if name in catalog_set)
                names = [name for pair in zip_longest(names, fresh_catalog) for name in pair if name is not None]
        if len(available) > slots:
            required = {owners[name] for name in names if name in owners}
            available.sort(key=lambda account: account not in required)
            available = available[:slots]
        assignments = distribute_candidates(available, names, owners)
        if not any(assignments.values()):
            return
        # Candidate and catalog reads can wait on their own SQLite writers. Keep them outside
        # the coordinator's write transaction so existing Telegram tasks can make progress.
        snapshot = {(run.id, run.account_id, run.status) for run in runs}
        await db.rollback()
        await write_transaction(db)
        if not await db.scalar(select(automation_allowed())):
            return
        current_runs = set(await db.execute(select(GroupSearchRun.id, GroupSearchRun.account_id, GroupSearchRun.status)
                           .where(GroupSearchRun.status.in_(ACTIVE))))
        if current_runs != snapshot:
            return
        ready = set(await rank_parser_accounts(db, available, ()))
        # A contended queue must not hold up the coordinator's writer. Reserve all
        # assignments in one short queue transaction, or retry on the next tick.
        with closing(connect(path)) as local, local:
            local.execute("PRAGMA busy_timeout=0")
            try:
                local.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    return
                raise
            for account, names in assignments.items():
                if not names or account not in ready:
                    continue
                filters = SearchFilters.model_validate({**criteria, "kinds": kinds, "check_rights": target.verify_writing
                                                        if target else True})
                run = await new_run(db, SearchOptions(account_id=account, queries=["@" + name for name in names],
                                                     filters=filters, target=target))
                run.filters = {**run.filters, WEB_VERIFICATION: True}
                local.executemany("INSERT OR IGNORE INTO verification_owner VALUES(?,?)",
                                  ((name, account) for name in names))
                local.executemany("UPDATE pending SET run_id=? WHERE username=? AND run_id IS NULL",
                                  ((run.id, name) for name in names))
                if len(accounts) == 1:
                    local.execute("UPDATE config SET run_id=? WHERE id=1", (run.id,))
                    local.execute("UPDATE candidate_verification SET run_started_at=? WHERE id=1", (run.started_at,))
                else:
                    local.execute("INSERT INTO verification_batch VALUES(?,?)", (run.id, run.started_at))
        await db.commit()


def distribute_candidates(accounts, names, owners):
    assigned = {account: [] for account in accounts}
    unique_names = dict.fromkeys(names)
    for name in unique_names:
        owner = owners.get(name)
        if owner in assigned and len(assigned[owner]) < 10:
            assigned[owner].append(name)
    queue = [(len(assigned[account]), index, account) for index, account in enumerate(accounts)
             if len(assigned[account]) < 10]
    heapify(queue)
    for name in unique_names:
        if not queue:
            break
        if name not in owners:
            load, index, account = heappop(queue)
            assigned[account].append(name)
            if load + 1 < 10:
                heappush(queue, (load + 1, index, account))
    return assigned


@asynccontextmanager
async def worker(sessions, path=WEB_DB, catalog=CATALOG):
    await asyncio.to_thread(init, path)
    current = await asyncio.to_thread(verification_state, path)
    batches = await asyncio.to_thread(verification_batches, path, current)
    retrying = set()
    if batches:
        async with sessions() as db:
            retrying = set(await db.scalars(select(GroupSearchRun.id).where(
                GroupSearchRun.id.in_([run_id for run_id, _ in batches]),
                GroupSearchRun.status == "running", recoverable_parser_retry(),
            )))
    # Verification is a standing automated process: a backend restart keeps its state and
    # batches running, and the coordinator requeues their interrupted tasks.
    if current["run_id"] and current["run_id"] not in retrying:
        async with sessions() as db:
            run = await db.get(GroupSearchRun, current["run_id"])
            if run and not current["run_started_at"]:
                run.filters = {**run.filters, WEB_VERIFICATION: True}
                await db.commit()
    stop = asyncio.Event()

    async def search():
        await asyncio.to_thread(tick, path, catalog, parallel=True)

    async def verify():
        async with verification_lock(path):
            await reconcile(sessions, path, catalog, batch_limit=None)

    async def run_bot_schedule():
        async with verification_lock(path):
            await schedule_bot_run(sessions, path)

    async def verify_web():
        await asyncio.to_thread(record_web_checks, path)

    tasks = tuple(asyncio.create_task(run_periodic(path, kind, stop, operation)) for kind, operation in (
        ("web_search", search), ("web_verification", verify_web), ("telegram_dispatch", verify),
        ("bot_schedule", run_bot_schedule),
    ))
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*tasks)

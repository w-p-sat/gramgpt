import asyncio
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.sqlite import insert

from automation_control import account_restricted, automation_allowed
from group_discovery_models import AUTOMATIC_PRESET, NATIVE_BATCH, NATIVE_CONTINUOUS, SEARCH_BOT, WEB_VERIFICATION, DiscoveredGroup, GroupSearchEvent, GroupSearchMatch, GroupSearchPreset, GroupSearchRun
from group_discovery_telegram import GroupSearchInterrupted, discover_public_groups
from models import CoordinatorRestriction, CoordinatorTask, CoordinatorTaskActivity, TelegramAccount, TelegramAccountAvailability
from parser_catalog import CATALOG, lookup_usernames, search as search_catalog
from parser_dispatch import sqlite_busy
from parser_telegram_load import ParserCoolingDown
from parser_geography import country_key, group_country
from parser_native_plan import (
    NATIVE_BATCH_SIZE, backfill_native_history, mode_for, native_plan, prune_queue, store_phrase,
)
from parser_service import write_transaction
from parser_targets import TARGET_GROUPS, TargetCriteria, assess
from parser_web_search import WEB_DB, parser_account_pool, read_web_findings, verification_owners
from telegram_service import DialogSyncError

ACTIVE = ("running", "paused")
COUNTERS = ("found", "new", "open", "closed", "review", "unavailable", "duplicates", "errors")


async def verification_spacing(db, account_id, instant):
    since = instant.replace(tzinfo=None) - timedelta(hours=24)
    waits, last = (await db.execute(select(
        func.count().filter(CoordinatorTaskActivity.error_category == "rate_limit"),
        func.max(CoordinatorTaskActivity.occurred_at),
    ).where(CoordinatorTaskActivity.account_id == account_id,
            CoordinatorTaskActivity.task_type == "group_search",
            CoordinatorTaskActivity.occurred_at >= since))).one()
    deadline = await db.scalar(select(func.max(CoordinatorTask.available_at)).where(
        CoordinatorTask.account_id == account_id, CoordinatorTask.task_type == "group_search",
        CoordinatorTask.last_error == "rate_limit", CoordinatorTask.available_at > instant.replace(tzinfo=None),
    ))
    adaptive = last + timedelta(seconds=min(60, 2 ** (1 + min(waits, 5)))) if last else None
    return max((stamp for stamp in (deadline, adaptive) if stamp is not None), default=None)
COUNTRIES = {
    "Україна": ("україна", "україні", "ukraine"), "Польща": ("польща", "польщі", "польше", "poland"),
    "Німеччина": ("німеччина", "німеччині", "германии", "germany", "deutschland"),
    "Швейцарія": ("швейцарія", "швейцарії", "швейцарии", "switzerland"),
    "Норвегія": ("норвегія", "норвегії", "норвегии", "norway"),
    "Нідерланди": ("нідерланди", "нідерландах", "нидерландах", "netherlands"),
    "Європа": ("європа", "європі", "европе", "europe"),
}


def now():
    return datetime.now(timezone.utc)


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


class SearchFilters(BaseModel):
    kinds: list[str] = Field(default_factory=lambda: ["group", "supergroup"], min_length=1, max_length=3)
    language: str | None = Field(None, max_length=16)
    geography: str | None = Field(None, max_length=80)
    min_members: int | None = Field(None, ge=0)
    max_members: int | None = Field(None, ge=0)
    title: str = Field("", max_length=120)
    description: str = Field("", max_length=120)
    stop_words: str = Field("", max_length=500)
    limit: int = Field(20, ge=1, le=50)
    open_only: bool = True
    available_only: bool = True
    check_rights: bool = True
    max_slow_mode: int | None = Field(None, ge=0, le=21600)
    min_online: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def validate_ranges(self):
        if set(self.kinds) - {"group", "supergroup", "channel"}:
            raise ValueError("Невідомий тип джерела")
        if self.min_members is not None and self.max_members is not None and self.min_members > self.max_members:
            raise ValueError("Некоректний діапазон учасників")
        return self


class SearchOptions(BaseModel):
    account_id: int = Field(gt=0)
    queries: list[str] = Field(min_length=1)
    filters: SearchFilters = Field(default_factory=SearchFilters)
    target: TargetCriteria | None = None

    @field_validator("queries")
    @classmethod
    def clean_queries(cls, queries):
        unique = {}
        for query in queries:
            text = " ".join(query.split())
            if text:
                if not 2 <= len(text) <= 160:
                    raise ValueError("Запит має містити від 2 до 160 символів")
                unique.setdefault(normalized(text), text)
        if not unique:
            raise ValueError("Додайте пошукові запити")
        return list(unique.values())


def thematic_fields(title, description):
    material = normalized(f"{title} {description or ''}")
    tokens = set(re.findall(r"\w+", material))
    topics = [name for name, aliases in COUNTRIES.items() if tokens.intersection(aliases)]
    ukrainian = bool(set(material) & set("іїєґ"))
    russian = bool(set(material) & set("ыэъё"))
    language = "uk" if ukrainian and not russian else "ru" if russian and not ukrainian else None
    return language, topics[0] if len(topics) == 1 else None


def matches_filters(row, language, geography, filters):
    members = row["members"]
    title, description = normalized(row["title"]), normalized(row["description"] or "")
    return (
        (not filters.language or language == filters.language)
        and (not filters.geography or country_key(geography) == country_key(filters.geography))
        and (filters.min_members is None or members is not None and members >= filters.min_members)
        and (filters.max_members is None or members is not None and members <= filters.max_members)
        and normalized(filters.title) in title
        and normalized(filters.description) in description
        and not any(word in f"{title} {description}" for value in filters.stop_words.split(",") if (word := normalized(value)))
        and (not filters.available_only or row["status"] != "unavailable")
        and (filters.max_slow_mode is None or row["slow_mode"] is not None and row["slow_mode"] <= filters.max_slow_mode)
        and (filters.min_online is None or row.get("online_count") is not None and row["online_count"] >= filters.min_online)
    )


def eligible_accounts():
    return select(TelegramAccount).outerjoin(TelegramAccountAvailability).where(
        TelegramAccount.enabled.is_(True), TelegramAccount.status == "connected",
        or_(TelegramAccountAvailability.account_id.is_(None), TelegramAccountAvailability.state == "available"),
    )


async def eligible_account(db, account_id):
    return await db.scalar(eligible_accounts().where(TelegramAccount.id == account_id))


async def rank_parser_accounts(db, pool, runs, blocked=()):
    from coordinator_service import account_task_load

    candidates = (await db.execute(eligible_accounts().with_only_columns(
        TelegramAccount.id, account_task_load(TelegramAccount.id, ("pending", "running")).label("assigned"),
        account_task_load(TelegramAccount.id, ("completed",)).label("completed"),
    ).where(
        TelegramAccount.id.in_(pool), TelegramAccount.id.not_in(blocked),
        ~account_restricted(TelegramAccount.id, now().replace(tzinfo=None)),
    ))).all()
    load = dict.fromkeys((row.id for row in candidates), 0)
    for run in runs:
        if run.account_id in load:
            load[run.account_id] += len(run.queries) - run.position
    return [row.id for row in sorted(candidates, key=lambda row: (load[row.id], row.assigned, row.completed, row.id))]


def recoverable_parser_retry():
    return select(CoordinatorTask.id).where(
        CoordinatorTask.id == GroupSearchRun.task_id, CoordinatorTask.status == "pending",
        CoordinatorTask.last_error == "rate_limit", CoordinatorTask.account_id == GroupSearchRun.account_id,
        select(CoordinatorRestriction.subject_id).where(
            CoordinatorRestriction.scope == "account", CoordinatorRestriction.subject_id == GroupSearchRun.account_id,
            CoordinatorRestriction.task_id == CoordinatorTask.id,
        ).correlate(GroupSearchRun, CoordinatorTask).exists(),
    ).correlate(GroupSearchRun).exists()


def group_search_module(filters):
    if filters.get(SEARCH_BOT):
        return "bot"
    return "verification" if filters.get(WEB_VERIFICATION) else "native"


async def native_observations(db, run):
    observations = run.counters.get("group_observations")
    if observations is not None:
        return {int(identity): count for identity, count in observations.items()}
    if not run.account_id:
        return {}
    # Older runs recorded only a shared keyword index and the first observation time.
    matches = select(GroupSearchMatch.group_id).where(
        GroupSearchMatch.group_id == DiscoveredGroup.id,
        GroupSearchMatch.query.in_([normalized(word) for word in run.queries[:run.position]]),
    ).exists()
    ids = await db.scalars(select(DiscoveredGroup.id).where(
        DiscoveredGroup.first_seen_at.between(run.started_at, run.finished_at or now().isoformat()),
        func.json_extract(DiscoveredGroup.metadata_json, "$.checked_account_id") == run.account_id,
        matches,
    ))
    return dict.fromkeys(ids, 1)


async def latest_native_batch(db, preset_id):
    query = select(GroupSearchRun).where(
        func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET) == preset_id,
        func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_(None),
        func.json_extract(GroupSearchRun.filters, "$." + WEB_VERIFICATION).is_(None),
    )
    latest = await db.scalar(query.order_by(GroupSearchRun.id.desc()).limit(1))
    if latest is None:
        return []
    batch = latest.filters.get(NATIVE_BATCH)
    if batch:
        return list(await db.scalars(query.where(
            func.json_extract(GroupSearchRun.filters, "$." + NATIVE_BATCH) == batch,
        ).order_by(GroupSearchRun.id)))
    # Legacy sibling batches were created milliseconds apart in one transaction
    # and their keyword partitions never overlap.
    earliest = (datetime.fromisoformat(latest.started_at) - timedelta(seconds=1)).isoformat()
    legacy = await db.scalars(query.where(
        GroupSearchRun.started_at.between(earliest, latest.started_at),
        func.json_extract(GroupSearchRun.filters, "$." + NATIVE_BATCH).is_(None),
    ).order_by(GroupSearchRun.id.desc()))
    selected, words = [], set()
    for run in legacy:
        if words.intersection(run.queries):
            break
        words.update(run.queries)
        selected.append(run)
    return selected[::-1]


DATA_WAIT = timedelta(minutes=30)


def wait_for_data(run, instant):
    """A continuous search with nothing promising left waits for new data instead of ending:
    new confirmed groups, a retired pattern due for its retest, or a refreshable phrase."""
    if run.status != "running":
        return
    run.counters = {**run.counters, "waiting_reason": "no_new_queries",
                    "retry_not_before": (instant + DATA_WAIT).isoformat()}


def resume_after_data(run):
    run.counters = {key: value for key, value in run.counters.items()
                    if key not in {"waiting_reason", "retry_not_before"}}


def native_pool(preset):
    """Accounts chosen for the preset's native search, or None when no explicit choice was saved."""
    pool = ((preset.options or {}).get("account_assignments") or {}).get("native") if preset else None
    return pool if isinstance(pool, list) else None


async def deselected(db, run):
    """True when a preset's native search run belongs to an account the user removed from the parser pool."""
    if run.filters.get(SEARCH_BOT) or run.filters.get(WEB_VERIFICATION) or not run.filters.get(AUTOMATIC_PRESET):
        return False
    pool = native_pool(await db.get(GroupSearchPreset, run.filters[AUTOMATIC_PRESET]))
    return pool is not None and run.account_id not in pool


def manual_native(run):
    return not (run.filters.get(SEARCH_BOT) or run.filters.get(WEB_VERIFICATION) or run.filters.get(AUTOMATIC_PRESET))


async def manual_pool(path=None):
    return await asyncio.to_thread(parser_account_pool, path or CATALOG.with_name(WEB_DB.name))


async def pool_account(db, run, pool):
    """Account allowed to continue a manual native run: its own while chosen, else the best available chosen one."""
    if pool is None or not manual_native(run) or run.account_id in pool:
        return run.account_id
    active = list(await db.scalars(select(GroupSearchRun).where(GroupSearchRun.status.in_(ACTIVE),
                                                                GroupSearchRun.id != run.id)))
    # Ranking skips disabled, disconnected, unavailable and Telegram-restricted accounts.
    return next(iter(await rank_parser_accounts(db, pool, active)), None)


def hand_over(db, run, account_id):
    # The run keeps its position, so only the queries not yet searched move to the chosen account.
    run.counters = {**run.counters, "previous_accounts": [*run.counters.get("previous_accounts", []), run.account_id]}
    run.account_id = account_id
    add_event(db, run, "account_reassigned")


def finish_deselected(db, run, timestamp):
    # Unsearched phrases stay out of the history, so the next batch hands them to a chosen account.
    run.status, run.finished_at, run.task_id = "completed", timestamp.isoformat(), None
    run.counters = {**run.counters, "waiting_reason": "account_deselected"}
    add_event(db, run, "account_deselected")


async def refill_continuous(db, run):
    """Append the next adaptive batch to a continuous native run; False when none is left.

    A run whose preset was edited or removed ends instead of waiting forever: the next launch
    plans from the current preset, and the executed phrases stay in its history."""
    if not run.filters.get(NATIVE_CONTINUOUS):
        return False
    preset = await db.get(GroupSearchPreset, run.filters.get(AUTOMATIC_PRESET))
    if not preset or mode_for(preset.options) != mode_for(run.filters) or preset.options.get("target") != run.filters.get("target"):
        run.status, run.finished_at, run.task_id = "completed", now().isoformat(), None
        run.counters = {**run.counters, "waiting_reason": "preset_changed"}
        add_event(db, run, "preset_changed")
        return False
    phrases, skipped, filtered = await native_plan(db, preset, expand=True, limit=NATIVE_BATCH_SIZE)
    run.counters = {**run.counters, "skipped_queries": skipped, "filtered_queries": filtered}
    run.queries = [*run.queries, *phrases]
    return bool(phrases)


def add_event(db, run, category):
    db.add(GroupSearchEvent(run_id=run.id, position=run.position, category=category, at=now().isoformat()))


async def new_run(db, options, *, recheck_ids=None):
    run = GroupSearchRun(
        account_id=options.account_id, queries=options.queries,
        filters={**options.filters.model_dump(), **({"target": options.target.model_dump()} if options.target else {})},
        status="running", started_at=now().isoformat(), counters=dict.fromkeys(COUNTERS, 0),
        recheck=recheck_ids is not None, recheck_ids=recheck_ids,
    )
    db.add(run)
    await db.flush()
    add_event(db, run, "started")
    return run


async def begin_result_write(db):
    for attempt in range(3):
        try:
            await write_transaction(db)
            return
        except Exception as error:
            if attempt == 2 or not sqlite_busy(error):
                raise
            await db.rollback()
            await asyncio.sleep(.2 * (2 ** attempt))


class GroupDiscovery:
    def __init__(self, coordinator):
        self.coordinator = coordinator

    async def recover(self, db):
        await backfill_native_history(db)
        # Native searches the user left running continue after a restart; only manual
        # @en_SearchBot runs, which spend the bot's limited searches, wait for the user again.
        recovered = await db.scalars(update(GroupSearchRun).where(
            GroupSearchRun.status == "running",
            func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_not(None),
            ~recoverable_parser_retry(),
            func.coalesce(func.json_extract(GroupSearchRun.filters, "$._bot_use_settings"), False).is_(False),
            func.coalesce(func.json_extract(GroupSearchRun.filters, "$._bot_schedule.enabled"), False).is_(False),
            func.coalesce(func.json_extract(GroupSearchRun.filters, "$." + NATIVE_CONTINUOUS), False).is_(False),
            # Candidate verification batches continue with their verification process.
            func.coalesce(func.json_extract(GroupSearchRun.filters, "$." + WEB_VERIFICATION), False).is_(False),
        )
                                     .values(status="paused").returning(GroupSearchRun))
        for run in recovered:
            add_event(db, run, "paused")
        await db.commit()

    async def prepare(self, db, settings, slots, *, verification_only=None):
        from coordinator_service import CoordinatorQueueFull

        if slots == 0:
            return
        timestamp = now()
        runs_query = select(GroupSearchRun).outerjoin(CoordinatorTask, GroupSearchRun.task_id == CoordinatorTask.id).where(
            GroupSearchRun.status == "running",
            or_(func.json_extract(GroupSearchRun.counters, "$.retry_not_before").is_(None),
                func.json_extract(GroupSearchRun.counters, "$.retry_not_before") <= timestamp.isoformat()),
            ~account_restricted(GroupSearchRun.account_id, timestamp.replace(tzinfo=None)),
            (GroupSearchRun.task_id.is_(None)) | CoordinatorTask.status.in_(("failed", "completed")),
        )
        if verification_only is not None:
            marker = func.coalesce(func.json_extract(GroupSearchRun.filters, "$." + WEB_VERIFICATION), False)
            runs_query = runs_query.where(marker.is_(verification_only))
        ready = await db.scalar(runs_query.with_only_columns(GroupSearchRun.id).limit(1))
        due = None if verification_only else await db.scalar(select(GroupSearchPreset.id).where(
            GroupSearchPreset.next_at <= timestamp.isoformat(),
        ).limit(1))
        if ready is None and due is None:
            await db.rollback()
            return
        await db.rollback()
        await write_transaction(db)
        if not await db.scalar(select(automation_allowed())):
            await db.rollback()
            return
        if due is not None:
            preset = await db.get(GroupSearchPreset, due)
            if preset and preset.interval_minutes and preset.next_at and preset.next_at <= timestamp.isoformat():
                preset.next_at = (timestamp + timedelta(minutes=preset.interval_minutes)).isoformat()
                identifier = preset.options.get("account_id")
                if (pool := native_pool(preset)) is not None:
                    identifier = next(iter(await rank_parser_accounts(db, pool, ())), None)
                if identifier and (preset.options.get("target") or {}).get("telegram_search") != "disabled":
                    existing = await db.scalar(select(GroupSearchRun.id).where(GroupSearchRun.status.in_(ACTIVE),
                        or_(GroupSearchRun.status != "paused", GroupSearchRun.task_id.is_not(None),
                            func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_(None)),
                        or_(GroupSearchRun.account_id == identifier,
                            func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET) == preset.id)).limit(1))
                    if existing is None and await eligible_account(db, identifier):
                        phrases, skipped, filtered = await native_plan(db, preset, expand=True, limit=NATIVE_BATCH_SIZE)
                        if phrases:
                            options = SearchOptions.model_validate({**preset.options, "queries": phrases})
                            run = await new_run(db, options)
                            run.filters = {**run.filters, AUTOMATIC_PRESET: preset.id,
                                           NATIVE_BATCH: f"scheduled:{run.id}:{run.started_at}"}
                            run.counters = {**run.counters, "skipped_queries": skipped, "filtered_queries": filtered}
        runs = await db.scalars(runs_query.order_by(
            func.coalesce(func.json_extract(GroupSearchRun.counters, "$.dispatched_at"), GroupSearchRun.started_at),
            GroupSearchRun.id,
        ).limit(slots))
        pool, pool_loaded = None, False
        for run in runs:
            task = await db.get(CoordinatorTask, run.task_id) if run.task_id is not None else None
            if manual_native(run) and not pool_loaded:
                pool, pool_loaded = await manual_pool(), True
            successor = await pool_account(db, run, pool)
            if successor is not None and successor != run.account_id:
                hand_over(db, run, successor)
            if await deselected(db, run):
                finish_deselected(db, run, timestamp)
            elif successor is None:
                run.status = "paused"
                add_event(db, run, "account_deselected")
            elif not await eligible_account(db, run.account_id):
                run.status = "paused"
                add_event(db, run, "account_unavailable")
            elif task and task.status in ("failed", "completed"):
                if task.status == "failed":
                    add_event(db, run, task.last_error or "failed")
                    managed = run.filters.get(NATIVE_CONTINUOUS) or run.filters.get(WEB_VERIFICATION)
                    if managed and task.last_error in {"timeout", "unavailable", "interrupted"}:
                        run.counters = {**run.counters, "retry_not_before": (timestamp + timedelta(minutes=5)).isoformat()}
                    elif not (run.filters.get(WEB_VERIFICATION) and task.last_error == "rate_limit"):
                        run.status = "paused"
                run.task_id = None
            elif task is None and run.position >= len(run.queries):
                if run.filters.get(NATIVE_CONTINUOUS) and run.filters.get(AUTOMATIC_PRESET):
                    if await refill_continuous(db, run):
                        resume_after_data(run)
                        add_event(db, run, "queries_refilled")
                    else:
                        wait_for_data(run, timestamp)
                    continue
                run.status, run.finished_at = "completed", timestamp.isoformat()
                run.counters = {**run.counters, "waiting_reason": "no_new_queries"}
            elif task is None:
                if await prune_queue(db, run, timestamp):
                    add_event(db, run, "queries_dropped")
                    if run.position >= len(run.queries) and not await refill_continuous(db, run):
                        wait_for_data(run, timestamp)
                        continue
                try:
                    task = await self.coordinator._insert_task(
                        db, "group_search", None, chat_id=None, dedupe_key=None, settings=settings,
                        target_account_id=run.account_id,
                    )
                    run.task_id = task.id
                    task.module = group_search_module(run.filters)
                    task.available_at = await verification_spacing(db, run.account_id, timestamp)
                    run.counters = {**run.counters, "dispatched_at": timestamp.isoformat()}
                except CoordinatorQueueFull:
                    break
        await db.commit()

    async def search_task(self, db, task):
        task_id, account_id = task.id, task.account_id
        run = await db.scalar(select(GroupSearchRun).where(GroupSearchRun.task_id == task_id))
        if not run or run.status != "running" or run.account_id != account_id:
            return
        account = await eligible_account(db, account_id)
        if not account:
            return
        filters = SearchFilters.model_validate(run.filters)
        target = TargetCriteria.model_validate(run.filters["target"]) if run.filters.get("target") else None
        if target:
            filters.check_rights = target.verify_writing
        run_id, position, keyword, phone = run.id, run.position, run.queries[run.position], account.phone
        if run.filters.get(SEARCH_BOT):
            from parser_web_api import run_bot_page

            await run_bot_page(db, task_id, run, phone, target, filters.model_dump())
            return
        coordinated = bool(run.filters.get(AUTOMATIC_PRESET)) and not keyword.startswith("@")
        verify_target = bool(run.filters.get(WEB_VERIFICATION) and target)
        recent = set()
        owners = {}
        if coordinated:
            cached = select(DiscoveredGroup.id).where(DiscoveredGroup.checked_at >= (now() - timedelta(days=7)).isoformat())
            if target and target.verify_writing and target.account_rights:
                cached = cached.where(func.json_extract(DiscoveredGroup.metadata_json, "$.checked_account_id") == account_id)
            recent = set(await db.scalars(cached))
        criteria = filters.model_dump()
        search_metrics = dict.fromkeys(("cached", "owned_elsewhere", "filtered"), 0)

        def inspect_candidate(peer_id, title, name, kind):
            if peer_id in recent:
                search_metrics["cached"] += 1
                return False
            if owners.get(name.lower(), account_id) != account_id:
                search_metrics["owned_elsewhere"] += 1
                return False
            outcome, _ = assess({"title": title, "username": name, "kind": kind}, target, criteria, public=True)
            if outcome in {"irrelevant", "rejected"}:
                search_metrics["filtered"] += 1
                return False
            return True

        def needs_details(snapshot):
            language, _ = thematic_fields(snapshot["title"], None)
            category, _ = assess(snapshot, target, criteria, public=True)
            return (bool((target.languages or filters.language) and not language) or category == "review"
                    or bool(target.countries or target.cities or target.professions or filters.description or filters.stop_words or target.stop_words)
                    or (snapshot["members"] is None and (filters.min_members is not None or filters.max_members is not None))
                    or filters.max_slow_mode is not None or filters.min_online is not None)
        expected = run.recheck_ids[position] if run.recheck_ids else None
        entry = {}

        def diagnose(outcome, reason):
            entry.update(outcome=outcome, reason=reason)

        await db.rollback()

        if coordinated and target:
            owners = await asyncio.to_thread(verification_owners, CATALOG.with_name(WEB_DB.name))
        if verify_target and not expected and keyword.startswith("@"):
            from parser_web_api import recent_checked_group

            name = keyword[1:].lower()
            cached_group = await db.scalar(select(DiscoveredGroup).where(
                func.lower(DiscoveredGroup.username) == name,
            ).order_by(DiscoveredGroup.checked_at.desc()).limit(1))
            fresh = cached_group and (
                recent_checked_group(cached_group, target, account_id, now(), criteria)
                or not target.verify_writing and cached_group.status != "unavailable"
                and cached_group.checked_at >= (now() - timedelta(days=7)).isoformat()
                and (cached_group.metadata_json.get("metadata_complete") is True
                     or cached_group.description is not None)
            )
            await db.rollback()
            if fresh:
                reason = "recent_telegram_verification"
            else:
                findings = await asyncio.to_thread(read_web_findings, CATALOG.with_name(WEB_DB.name), target, criteria)
                finding = findings.get(name)
                reason = finding["reason"] if finding and finding["category"] in {*TARGET_GROUPS, "irrelevant", "rejected"} else None
            if reason:
                await write_transaction(db)
                run = await db.get(GroupSearchRun, run_id)
                if (run.status != "running" or run.position != position or run.task_id != task_id
                        or not await db.scalar(select(automation_allowed()))):
                    await db.rollback()
                    return
                outcomes = {**run.counters.get("candidate_outcomes", {}),
                            str(position): {"outcome": "web_resolved", "reason": reason}}
                run.counters = {**run.counters, "candidate_outcomes": outcomes}
                add_event(db, run, "web_resolved")
                run.position += 1
                run.task_id = None
                if run.position == len(run.queries):
                    run.status, run.finished_at = "completed", now().isoformat()
                await db.commit()
                return

        async def can_continue():
            found = await db.scalar(select(GroupSearchRun.id).where(
                GroupSearchRun.id == run_id, GroupSearchRun.task_id == task_id, GroupSearchRun.status == "running",
                automation_allowed(),
            ))
            await db.rollback()
            return found is not None

        try:
            async with asyncio.timeout(55):
                direct = not expected and re.fullmatch(r"@[a-zA-Z0-9_]{1,32}", keyword)
                candidates = [] if coordinated or expected or direct or filters.limit < 2 or "supergroup" not in filters.kinds else await asyncio.to_thread(
                    search_catalog, CATALOG, keyword, language=filters.language, country=filters.geography,
                    min_members=filters.min_members, max_members=filters.max_members, limit=min(5, filters.limit // 2),
                )
                results = await discover_public_groups(
                    phone, query=None if expected or direct else keyword,
                    username=keyword.removeprefix("@") if expected or direct else None,
                    limit=filters.limit, kinds=filters.kinds, check_rights=filters.check_rights, can_continue=can_continue,
                    **({"diagnose": diagnose} if direct else {}),
                    **({"global_groups": True} if target and target.telegram_search == "global" and not direct and not expected else {}),
                    **({"inspect_candidate": inspect_candidate} if coordinated and target else {}),
                    **({"search_metrics": search_metrics} if coordinated else {}),
                    **({"needs_details": needs_details} if target and not filters.check_rights else {}),
                    **({"catalog_usernames": [row["username"] for row in candidates]} if candidates and not direct else {}),
                )
                catalog_matches = await asyncio.to_thread(lookup_usernames, CATALOG, [row["username"] for row in results])
        except GroupSearchInterrupted:
            return
        except ParserCoolingDown:
            raise
        except Exception as error:
            await begin_result_write(db)
            current = await db.get(GroupSearchRun, run_id)
            if current and current.position == position and current.status in ACTIVE:
                category = error.category if isinstance(error, DialogSyncError) else "timeout" if isinstance(error, TimeoutError) else "failed"
                if category not in ("rate_limit", "unauthorized", "timeout", "unavailable"):
                    category = "failed"
                add_event(db, current, category)
                outcomes = dict(current.counters.get("candidate_outcomes", {}))
                if direct:
                    outcomes[str(position)] = {"outcome": "verification_error", "reason": "telegram_" + category}
                current.counters = {**current.counters, "errors": current.counters.get("errors", 0) + 1,
                                    "last_failure": {"type": type(error).__name__, "category": category,
                                                     "at": now().isoformat(), "position": position},
                                    **({"candidate_outcomes": outcomes} if direct else {})}
            await db.commit()
            raise
        await begin_result_write(db)
        run = await db.get(GroupSearchRun, run_id)
        if (run.status != "running" or run.position != position or run.task_id != task_id
                or not await db.scalar(select(automation_allowed()))):
            await db.rollback()
            return
        if expected:
            results = [snapshot for snapshot in results if snapshot["id"] == expected]
            saved = await db.get(DiscoveredGroup, expected)
            if not results and saved:
                unknown = dict.fromkeys(saved.metadata_json["rights"])
                results = [{**saved.metadata_json, "username": None, "link": None, "status": "unavailable",
                            "rights": unknown, "account_rights": unknown}]
        counts = dict(run.counters)
        counts.pop("retry_not_before", None)
        confirmed_new = 0
        observations = dict(counts.get("group_observations", {}))
        if direct and not results:
            add_event(db, run, "catalog_not_found")
        for snapshot in results:
            group = await db.get(DiscoveredGroup, snapshot["id"])
            if group and snapshot.get("metadata_complete") is False and snapshot.get("public_access"):
                snapshot = {**snapshot,
                            "description": snapshot["description"] if snapshot["description"] is not None else group.description,
                            "members": snapshot["members"] if snapshot["members"] is not None else group.members,
                            "history_readable": group.metadata_json.get("history_readable")}
            language, geography = thematic_fields(snapshot["title"], snapshot["description"])
            catalog_row = catalog_matches.get((snapshot["username"] or "").lower())
            if catalog_row and catalog_row["telegram_id"] not in (None, snapshot["id"]):
                catalog_row = None
            if catalog_row:
                language = catalog_row["language"] or language
                geography = catalog_row["country"] or geography
            elif group and group.metadata_json.get("origins"):
                language, geography = group.language or language, group.geography or geography
            if target:
                geography = group_country({**snapshot, "country": (
                    catalog_row["country"] if catalog_row else
                    group.geography if group and (group.metadata_json.get("origins")
                                                  or snapshot.get("metadata_complete") is False) else None
                )}, target.countries)
            if not expected and snapshot["kind"] not in filters.kinds:
                continue
            if not expected and not verify_target and not matches_filters(snapshot, language, geography, filters):
                continue
            if expected and group is None:
                continue
            if direct and snapshot["kind"] in ("group", "supergroup"):
                state = snapshot["status"]
                if target and state == "unavailable" and snapshot.get("username") and snapshot.get("public_access") is False:
                    state = "review"
                diagnose("open" if state == "limited" else state, {
                    "open": "telegram_public_text_allowed", "limited": "telegram_public_text_allowed",
                    "closed": "telegram_default_text_restricted", "review": "telegram_text_rights_unknown",
                    "unavailable": "telegram_group_unavailable",
                }[state])
                if state != "unavailable":
                    entry["snapshot"] = {
                        "telegram_id": snapshot["id"], "username": snapshot["username"], "title": snapshot["title"],
                        "description": snapshot["description"], "kind": snapshot["kind"], "members": snapshot["members"],
                        "language": language, "country": geography,
                    }
            if snapshot["username"]:
                aliases = await db.scalars(select(DiscoveredGroup).where(
                    func.lower(DiscoveredGroup.username) == snapshot["username"].lower(),
                    DiscoveredGroup.id != snapshot["id"],
                ))
                for previous in aliases:
                    previous.username = None
                    previous.metadata_json = {**previous.metadata_json, "username": None, "link": None}
            counts["found"] += 1
            counts["duplicates" if group else "new"] += 1
            counts["open" if snapshot["status"] == "limited" else snapshot["status"]] += 1
            instant = now().isoformat()
            source_metadata = {"origins": catalog_row["origins"], "topic": catalog_row["topic"]} if catalog_row else {}
            if group:
                known_origins = group.metadata_json.get("origins", [])
                origins = source_metadata.get("origins", [])
                merged = {tuple(origin[key] for key in ("source", "url", "license", "attribution")): origin
                          for origin in [*known_origins, *origins]}
                if merged:
                    source_metadata = {"origins": list(merged.values()),
                                       "topic": source_metadata.get("topic") or group.metadata_json.get("topic")}
            evidence = {**snapshot, "checked_account_id": account_id, **source_metadata}
            if group and not filters.check_rights and snapshot["status"] != "unavailable":
                previous = group.metadata_json
                evidence["rights"] = previous.get("rights", snapshot["rights"])
                if previous.get("checked_account_id") == account_id:
                    evidence["account_rights"] = previous.get("account_rights", snapshot["account_rights"])
                if snapshot.get("public_access") and group.status in {"open", "closed", "limited"}:
                    evidence["status"] = group.status
            values = dict(
                title=snapshot["title"], username=snapshot["username"], description=snapshot["description"],
                kind=snapshot["kind"], status=evidence["status"], members=snapshot["members"], language=language,
                geography=geography, search_title=normalized(snapshot["title"]),
                metadata_json=evidence,
                checked_at=instant,
            )
            if group:
                for key, value in values.items():
                    setattr(group, key, value)
            else:
                db.add(DiscoveredGroup(id=snapshot["id"], first_seen_at=instant, **values))
                await db.flush()
            if not expected:
                await db.execute(insert(GroupSearchMatch).values(
                    group_id=snapshot["id"], query=normalized(keyword),
                ).on_conflict_do_nothing())
            if target:
                category, _ = assess({**evidence, "language": language, "country": geography},
                                     target, filters.model_dump(),
                                     checked=True, account_id=account_id)
                counts["target_" + category] = counts.get("target_" + category, 0) + 1
                if group is None and category == "confirmed" and evidence.get("public_access") is True:
                    confirmed_new += 1
                    if direct:
                        entry["new_target"] = True
            if coordinated:
                identity = str(snapshot["id"])
                observations[identity] = observations.get(identity, 0) + 1
        if coordinated:
            counts["group_observations"] = observations
        metric_keys = ("found", "new", "duplicates", "target_confirmed", "target_manual_access",
                       "target_irrelevant", "target_rejected")
        counts["query_metrics"] = {**counts.get("query_metrics", {}), str(position): {
            "at": now().isoformat(),
            "confirmed_new": confirmed_new,
            **({"telegram": search_metrics} if "returned" in search_metrics else {}),
            **{key: counts.get(key, 0) - run.counters.get(key, 0) for key in metric_keys},
        }}
        add_event(db, run, "query_completed")
        if direct:
            if not entry:
                diagnose("unavailable", "telegram_no_public_group")
            counts["candidate_outcomes"] = {**counts.get("candidate_outcomes", {}), str(position): entry}
        run.counters, run.position = counts, position + 1
        run.task_id = None
        if coordinated:
            await store_phrase(db, run.filters[AUTOMATIC_PRESET], mode_for(run.filters), keyword,
                               counts["query_metrics"][str(position)]["at"], counts["query_metrics"][str(position)])
        if coordinated and await deselected(db, run):
            finish_deselected(db, run, now())
        elif run.position == len(run.queries) and not (coordinated and await refill_continuous(db, run)):
            if coordinated and run.filters.get(NATIVE_CONTINUOUS):
                wait_for_data(run, now())
            else:
                run.status, run.finished_at = "completed", now().isoformat()
        await db.commit()

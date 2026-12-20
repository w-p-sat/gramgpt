"""Parser V3 analytics and self-diagnosis.

Keeps the ledger of when groups entered each preset's target catalog, reports growth and
search strategy, and checks that search, verification and the coordinator actually progress.
Safe faults are repaired automatically with a bounded number of attempts; the rest are reported
with their cause and the action needed.
"""
import asyncio
import logging
import sqlite3
from collections import Counter
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.sqlite import insert

from automation_control import automation_allowed
from group_discovery_models import (
    AUTOMATIC_PRESET, NATIVE_CONTINUOUS, SEARCH_BOT, WEB_VERIFICATION, CatalogLedger, GroupSearchEvent,
    GroupSearchPreset, GroupSearchRun, NativeSearchHistory,
)
from models import CoordinatorTask, CoordinatorTaskActivity
from parser_native_plan import EXHAUST_TRIALS, EXPLORE_TRIALS, mode_for, preset_learned_terms, yield_model
from parser_telegram_load import PARSER_TASKS, ParserFlood, ParserRpcState, flood_list, load_status

log = logging.getLogger(__name__)
CHECK_INTERVAL = 180
STALE_TASK = timedelta(minutes=5)
STALL = timedelta(minutes=20)
BOT_STALL = timedelta(minutes=30)
HEAL_WINDOW = timedelta(hours=1)
HEAL_LIMIT = {"coordinator": 3, "stale_tasks": 20}

QUOTA_STATES = {"quota", "local_quota", "free_credit_required", "free_credit_exhausted"}

_inventory = None
_state = {"checked_at": None, "health": [], "synced": {}, "first_synced": {}, "heals": []}


def register_inventory(function):
    """The target-catalog builder of the group search API (preset_id, db, view, q) -> (items, counts)."""
    global _inventory
    _inventory = function


def utc_now():
    return datetime.now(timezone.utc)


def stamp(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


async def sync_ledger(db, preset_id, instant=None):
    """Record target groups not yet in the ledger. The first sync of a preset dates existing
    groups by when they were found, so history is not counted as fresh growth."""
    if _inventory is None:
        return 0
    instant = instant or utc_now()
    items, _ = await _inventory(preset_id, db, "target", "")
    await db.rollback()
    known = set(await db.scalars(select(CatalogLedger.key).where(CatalogLedger.preset_id == preset_id)))
    first = not known
    rows = []
    for item in items:
        if item["key"] in known:
            continue
        identity = item["key"].split(":", 1)
        found = stamp(item.get("first_seen_at")) or stamp(item.get("checked_at")) or instant
        rows.append(dict(preset_id=preset_id, key=item["key"],
                         telegram_id=int(identity[1]) if identity[0] == "id" else None,
                         username=(item.get("username") or None), backfilled=first,
                         entered_at=(min(found, instant) if first else instant).isoformat()))
    if rows:
        await db.execute(insert(CatalogLedger).on_conflict_do_nothing(), rows)
    await db.commit()
    _state["synced"][preset_id] = instant
    _state["first_synced"].setdefault(preset_id, instant)
    return len(rows)


async def growth(db, preset_id, instant, since=None, until=None):
    async def count(start, end=None):
        query = select(func.count()).select_from(CatalogLedger).where(
            CatalogLedger.preset_id == preset_id, CatalogLedger.entered_at >= start.isoformat())
        if end is not None:
            query = query.where(CatalogLedger.entered_at < end.isoformat())
        return await db.scalar(query)

    total = await db.scalar(select(func.count()).select_from(CatalogLedger).where(CatalogLedger.preset_id == preset_id))
    last = await db.scalar(select(func.max(CatalogLedger.entered_at)).where(
        CatalogLedger.preset_id == preset_id, CatalogLedger.backfilled.is_(False)))
    result = {
        "total": total, "last_entered_at": last,
        "m15": await count(instant - timedelta(minutes=15)), "h1": await count(instant - timedelta(hours=1)),
        "h24": await count(instant - timedelta(hours=24)),
        "synced_at": _state["synced"].get(preset_id).isoformat() if _state["synced"].get(preset_id) else None,
    }
    if since is not None:
        end = until or instant
        result["period"] = await count(since, end)
        hours = max((end - since).total_seconds() / 3600, 1 / 60)
        result["period_per_hour"] = round(result["period"] / hours, 2)
    return result


async def native_statistics(db, preset_id, mode, since):
    rows = (await db.execute(select(
        func.count(), func.sum(NativeSearchHistory.confirmed_new), func.sum(NativeSearchHistory.new_groups),
        func.sum(case((func.coalesce(func.json_extract(NativeSearchHistory.metrics, "$.telegram.returned"), 0) == 0, 1),
                      else_=0)),
        func.sum(case((NativeSearchHistory.confirmed_new > 0, 1), else_=0)),
    ).where(NativeSearchHistory.preset_id == preset_id, NativeSearchHistory.mode == mode,
            NativeSearchHistory.completed_at >= since.isoformat()))).one()
    return {"phrases": rows[0] or 0, "confirmed_new": rows[1] or 0, "new_groups": rows[2] or 0,
            "empty": rows[3] or 0, "productive": rows[4] or 0}


async def strategy(db, preset):
    mode = mode_for(preset.options)
    model = await yield_model(db, preset.id, mode)
    rows = []
    for template, (tries, gain, found, last) in model.templates.items():
        rows.append({"template": template or "—", "tries": tries, "new_groups": found, "score": round(gain / tries, 2),
                     "state": model.retired(template) or ("exploring" if tries < EXPLORE_TRIALS else "active")})
    rows.sort(key=lambda row: (-row["score"], -row["tries"]))
    runs = list(await db.scalars(select(GroupSearchRun).where(
        func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET) == preset.id,
        func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_(None),
        func.json_extract(GroupSearchRun.filters, "$." + WEB_VERIFICATION).is_(None),
        GroupSearchRun.status.in_(("running", "paused")))))
    remaining = sum(len(run.queries) - run.position for run in runs)
    waiting = runs and all(run.counters.get("waiting_reason") == "no_new_queries" for run in runs if run.status == "running")
    state = ("paused" if runs and all(run.status == "paused" for run in runs) else "waiting" if waiting
             else "idle" if not runs else "running")
    dropped = sum(len(run.counters.get("dropped_queries", [])) for run in runs)
    skipped = sum(run.counters.get("skipped_queries", 0) for run in runs)
    return {
        "state": state, "remaining": remaining, "dropped": dropped, "skipped_repeats": skipped,
        "templates": rows[:12], "retired": sum(row["state"] == "retired" for row in rows),
        "exploring": sum(row["state"] == "exploring" for row in rows), "active": sum(row["state"] == "active" for row in rows),
        "retire_after": EXHAUST_TRIALS, "learned_terms": await preset_learned_terms(db, preset),
        "runs": [{"id": run.id, "status": run.status, "position": run.position, "total": len(run.queries),
                  "account_id": run.account_id, "waiting_reason": run.counters.get("waiting_reason")} for run in runs],
    }


def sources_summary(path):
    from parser_web_search import status as web_status

    try:
        engines = web_status(path)["engines"]
    except Exception as error:  # the web search database may be absent in a fresh install
        return {"error": type(error).__name__, "items": []}
    keys = ("id", "name", "status", "enabled", "remaining", "errors", "found_candidates", "duplicates",
            "verified_groups", "confirmed_new", "next_retry_at", "local_reset_at", "last_success_at")
    return {"items": [{key: engine.get(key) for key in keys} for engine in engines]}


def check(code, level, kind, message, action=None, **details):
    return {"code": code, "level": level, "kind": kind, "message": message, "action": action, **details}


def _allow_heal(name, instant):
    _state["heals"] = [(key, at) for key, at in _state["heals"] if instant - at < HEAL_WINDOW]
    if sum(key == name for key, _ in _state["heals"]) >= HEAL_LIMIT[name]:
        return False
    _state["heals"].append((name, instant))
    return True


async def diagnose(db, coordinator=None, autostart_allowed=None, *, heal=False, instant=None, web_path=None):
    """Distinguish technical faults from natural exhaustion; repair what is safe to repair."""
    instant = instant or utc_now()
    naive = instant.replace(tzinfo=None)
    results = []
    allowed = await db.scalar(select(automation_allowed()))
    if not allowed:
        results.append(check("automation_paused", "info", "manual", "Автоматичні операції вимкнено або призупинено",
                             "Увімкніть автоматичні операції, якщо пошук має працювати"))
    pause = await db.get(ParserRpcState, 0)
    floods = await flood_list(db, naive)
    if pause and pause.cooldown_until and pause.cooldown_until > naive:
        shared = any(row["scope"] == "shared" for row in floods)
        results.append(check("flood_wait", "info", "external", "Спільна пауза парсера після обмеження Telegram: " + (
                                 "обмежено кілька акаунтів поспіль" if shared else
                                 "ще не підтверджено, що обмеження стосується лише одного акаунта"),
                             "Відновлення автоматичне після завершення обмеження. Вебпошук і каталоги працюють",
                             until=pause.cooldown_until.isoformat() + "Z"))
        cooling = True
    else:
        cooling = False
    for row in floods:
        results.append(check("account_flood", "info", "external",
                             f"Telegram обмежив акаунт «{row['account_name'] or row['account_id']}»"
                             + (f", операція {row['method']}" if row["method"] else ""),
                             "Акаунт продовжить роботу автоматично після завершення обмеження",
                             until=row["until"], scope=row["scope"], account=row["account_id"]))

    if coordinator is not None and allowed and not coordinator.dispatch_running:
        wanted = autostart_allowed is None or await autostart_allowed()
        if wanted and heal and _allow_heal("coordinator", instant):
            try:
                await coordinator.start_background_worker("coordinator")
                results.append(check("coordinator_restarted", "warning", "technical",
                                     "Координатор не працював і був запущений автоматично"))
            except Exception as error:
                results.append(check("coordinator_down", "error", "technical",
                                     f"Координатор не працює: {type(error).__name__}",
                                     "Перевірте журнал backend і перезапустіть GramGPT"))
        elif wanted:
            results.append(check("coordinator_down", "error", "technical", "Координатор не працює",
                                 "Ліміт автоматичних запусків вичерпано. Перевірте журнал backend"))

    stale = list(await db.scalars(select(CoordinatorTask.id).where(
        CoordinatorTask.status == "running", CoordinatorTask.task_type.in_(PARSER_TASKS),
        CoordinatorTask.started_at < naive - STALE_TASK)))
    if stale:
        if heal and _allow_heal("stale_tasks", instant):
            await db.execute(update(CoordinatorTask).where(CoordinatorTask.id.in_(stale), CoordinatorTask.status == "running")
                             .values(status="pending", started_at=None, available_at=naive))
            await db.commit()
            results.append(check("stale_tasks_requeued", "warning", "technical",
                                 f"Повернуто до черги завислих завдань: {len(stale)}"))
        else:
            results.append(check("stale_tasks", "error", "technical", f"Завислих завдань парсера: {len(stale)}",
                                 "Перезапустіть GramGPT штатними скриптами"))

    timeouts = await db.scalar(select(func.count()).select_from(CoordinatorTaskActivity).where(
        CoordinatorTaskActivity.task_type.in_(PARSER_TASKS), CoordinatorTaskActivity.error_category == "timeout",
        CoordinatorTaskActivity.occurred_at >= naive - timedelta(minutes=30)))
    if timeouts >= 5:
        results.append(check("timeouts", "warning", "technical", f"Тайм-аутів завдань парсера за 30 хв: {timeouts}",
                             "Перевірте з’єднання з інтернетом і журнал backend"))

    running = list(await db.scalars(select(GroupSearchRun).where(
        GroupSearchRun.status == "running", func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_(None))))
    working = [run for run in running if run.counters.get("waiting_reason") != "no_new_queries"
               and run.position < len(run.queries)]

    async def last_completed(module):
        return await db.scalar(select(func.max(CoordinatorTaskActivity.occurred_at)).join(
            CoordinatorTask, CoordinatorTask.id == CoordinatorTaskActivity.task_id).where(
            CoordinatorTaskActivity.status == "completed", CoordinatorTask.task_type == "group_search",
            CoordinatorTask.module == module))

    if allowed and not cooling and working:
        progress = {module: await last_completed(module) for module in ("native", "verification")}
        latest = max((value for value in progress.values() if value), default=None)
        if latest is None or naive - latest > STALL:
            results.append(check("search_stalled", "error", "technical",
                                 "Пошук і перевірка не просуваються" + (
                                     f" {int((naive - latest).total_seconds() // 60)} хв" if latest else ""),
                                 "Перевірте доступність акаунтів і стан координатора"))
        elif any(run.filters.get(WEB_VERIFICATION) for run in working) and (
                progress["verification"] is None or naive - progress["verification"] > timedelta(minutes=45)):
            results.append(check("verification_stalled", "warning", "technical",
                                 "Перевірка кандидатів не обробляє черги понад 45 хв",
                                 "Перевірте акаунти перевірки і журнал backend"))
    # SearchBot runs are excluded above; a bot run reported as running without a single completed step
    # for half an hour is a hang, not a natural pause (quota waits leave the run, not a pending task).
    bots = list(await db.scalars(select(GroupSearchRun).where(
        GroupSearchRun.status == "running", func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_(True),
        GroupSearchRun.started_at < (instant - BOT_STALL).isoformat())))
    if allowed and not cooling and bots:
        latest = await last_completed("bot")
        if latest is None or naive - latest > BOT_STALL:
            results.append(check("bot_stalled", "error", "technical",
                                 f"Пошук через SearchBot не просувається: запусків без завершеного кроку {len(bots)}"
                                 + (f", останній крок {int((naive - latest).total_seconds() // 60)} хв тому" if latest else ""),
                                 "Перевірте журнал backend і стан акаунтів бота", runs=[run.id for run in bots]))
    if any(run.counters.get("waiting_reason") == "no_new_queries" for run in running):
        results.append(check("search_exhausted", "info", "natural",
                             "Перспективні пошукові напрямки вичерпано. Пошук очікує нових даних",
                             "Пошук продовжиться автоматично, щойно з’являться нові слова або повторні перевірки шаблонів"))

    owners = Counter((run.account_id, run.filters.get(AUTOMATIC_PRESET)) for run in running
                     if not run.filters.get(WEB_VERIFICATION))
    if duplicates := [owner for owner, amount in owners.items() if amount > 1]:
        results.append(check("duplicate_runs", "warning", "technical",
                             f"Акаунтів з кількома одночасними запусками пошуку: {len(duplicates)}",
                             "Зупиніть зайвий запуск у розділі «Джерела»"))

    presets = {run.filters.get(AUTOMATIC_PRESET) for run in running if run.filters.get(AUTOMATIC_PRESET)}
    for preset_id in presets:
        preset = await db.get(GroupSearchPreset, preset_id)
        if preset is None:
            continue
        recent = await native_statistics(db, preset_id, mode_for(preset.options), instant - timedelta(hours=2))
        if recent["phrases"] >= 20 and recent["empty"] == recent["phrases"]:
            results.append(check("search_empty", "warning", "technical",
                                 f"Усі {recent['phrases']} запитів за 2 год повернули порожній результат",
                                 "Можливе обмеження пошуку для акаунтів. Перевірте акаунти в Telegram"))
        elif recent["phrases"] >= 20 and recent["confirmed_new"] == 0:
            results.append(check("no_new_groups", "info", "natural",
                                 f"За 2 год {recent['phrases']} запитів не дали нових цільових груп",
                                 "Ймовірне вичерпання. Стратегія автоматично переходить до нових шаблонів"))
        synced = _state["synced"].get(preset_id)
        # Compare only the time the ledger has been watching, at least 30 minutes of it.
        watched = max(instant - timedelta(hours=2), _state["first_synced"].get(preset_id, instant))
        found = (await native_statistics(db, preset_id, mode_for(preset.options), watched))["confirmed_new"]
        if synced and instant - watched >= timedelta(minutes=30) and found >= 3:
            entered = await db.scalar(select(func.count()).select_from(CatalogLedger).where(
                CatalogLedger.preset_id == preset_id, CatalogLedger.backfilled.is_(False),
                CatalogLedger.entered_at >= watched.isoformat()))
            if entered == 0:
                results.append(check("catalog_not_growing", "error", "technical",
                                     "Пошук знайшов нові підтверджені групи, але вони не з’явилися в каталозі",
                                     "Перевірте фільтри пресета і журнал backend"))
        if synced is None or instant - synced > timedelta(minutes=15):
            results.append(check("stats_stale", "warning", "technical", "Статистика каталогу не оновлювалася понад 15 хв"))

    if web_path is not None:
        for engine in (await asyncio.to_thread(sources_summary, web_path))["items"]:
            if engine["status"] == "error" and (engine["errors"] or 0) >= 5:
                results.append(check("source_errors", "warning", "external",
                                     f"Джерело {engine['name']} систематично повертає помилки",
                                     "Джерело призупинено до наступної спроби", source=engine["id"],
                                     until=engine["next_retry_at"]))
            elif engine["enabled"] and engine["status"] == "auth_error":
                results.append(check("source_auth", "error", "external",
                                     f"Джерело {engine['name']} відхилило ключ доступу",
                                     "Замініть ключ у налаштуваннях джерела", source=engine["id"]))
            elif engine["enabled"] and engine["status"] in QUOTA_STATES:
                results.append(check("source_quota", "info", "external",
                                     f"Вичерпано квоту джерела {engine['name']}",
                                     "Джерело продовжить роботу після оновлення квоти", source=engine["id"],
                                     until=engine["next_retry_at"]))
    await db.rollback()
    return results


async def run_checks(sessions, coordinator=None, autostart_allowed=None, web_path=None):
    instant = utc_now()
    async with sessions() as db:
        presets = set(await db.scalars(select(func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET)).where(
            GroupSearchRun.started_at >= (instant - timedelta(days=7)).isoformat(),
            func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET).is_not(None)).distinct()))
        await db.rollback()
    for preset_id in presets:
        try:
            async with sessions() as db:
                await sync_ledger(db, int(preset_id), instant)
        except Exception:
            log.exception("Не вдалося оновити облік каталогу пресета %s", preset_id)
    async with sessions() as db:
        _state["health"] = await diagnose(db, coordinator, autostart_allowed, heal=True, instant=instant,
                                          web_path=web_path)
    _state["checked_at"] = instant


@asynccontextmanager
async def parser_health_worker(sessions, coordinator=None, autostart_allowed=None, web_path=None,
                               interval=CHECK_INTERVAL):
    async def loop():
        await asyncio.sleep(min(30, interval))
        while True:
            try:
                await run_checks(sessions, coordinator, autostart_allowed, web_path)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Самодіагностика Parser V3 завершилася помилкою")
            await asyncio.sleep(interval)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


EVENT_KINDS = {
    "launch": ("started", "running", "paused", "stopped", "completed", "account_reassigned"),
    "limit": ("rate_limit", "flood_wait", "slow_mode", "rate_limited", "service_limit", "bot_page_limit"),
    "quota": ("quota", "local_quota", "bot_quota_exhausted", "bot_quota_refresh_required"),
    "error": ("failed", "timeout", "unauthorized", "permanent", "error", "auth_error", "gateway_timeout", "network_error"),
    "warning": ("account_unavailable", "account_deselected", "preset_changed", "queries_dropped", "interrupted",
                "unavailable", "license_changed", "bot_keyword_skipped", "catalog_not_found"),
}
KIND_OF = {category: kind for kind, categories in EVENT_KINDS.items() for category in categories}
JOURNAL_PAGE = 50
JOURNAL_DEPTH = 2000


def _local_journal(path, query, names, limit):
    """Rows of one local SQLite journal; an absent database means no events yet."""
    if path is None or not Path(path).exists():
        return []
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            return [dict(zip(names, row)) for row in db.execute(query, (limit,))]
    except sqlite3.Error:
        log.warning("Журнал %s тимчасово недоступний", Path(path).name)
        return []


def _filter(column, kind):
    """SQL condition of one event kind; every unlisted category is ordinary work."""
    if kind is None:
        return "1=1"
    values = KIND_OF if kind == "work" else EVENT_KINDS[kind]
    return f"{column} {'NOT IN' if kind == 'work' else 'IN'} (" + ",".join(f"'{value}'" for value in values) + ")"


async def read_journal(db, web_path, catalog_path, source=None, kind=None, offset=0):
    """One chronological view over the existing histories; nothing is copied or deleted."""
    limit = min(offset, JOURNAL_DEPTH) + JOURNAL_PAGE + 1
    rows = []
    origin = case((func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_not(None), "bot"),
                  (func.json_extract(GroupSearchRun.filters, "$." + WEB_VERIFICATION).is_not(None), "verification"),
                  else_="telegram")
    if source in {None, "telegram", "bot", "verification"}:
        query = select(GroupSearchEvent.id, GroupSearchEvent.run_id, GroupSearchEvent.position, GroupSearchEvent.category,
                       GroupSearchEvent.at, GroupSearchRun.account_id, origin.label("source")).join(
            GroupSearchRun, GroupSearchRun.id == GroupSearchEvent.run_id).where(text(_filter("category", kind)))
        if source:
            query = query.where(origin == source)
        rows += [{"key": f"run:{row.id}", "at": row.at, "source": row.source, "category": row.category,
                  "run_id": row.run_id, "account_id": row.account_id, "position": row.position}
                 for row in (await db.execute(query.order_by(GroupSearchEvent.id.desc()).limit(limit))).all()]
    if source in {None, "telegram"} and kind in {None, "limit"}:
        rows += [{"key": f"flood:{row.id}", "at": row.at.replace(tzinfo=timezone.utc).isoformat(), "source": "telegram",
                  "category": "flood_wait", "account_id": row.account_id, "detail": row.method, "scope": row.scope,
                  "until": row.until.replace(tzinfo=timezone.utc).isoformat()}
                 for row in await db.scalars(select(ParserFlood).order_by(ParserFlood.id.desc()).limit(limit))]
    if source in {None, "web"}:
        rows += [{**row, "key": f"web:{row['key']}", "source": "web"} for row in await asyncio.to_thread(
            _local_journal, web_path, "SELECT id,at,status,provider,query,count FROM request WHERE "
            + _filter("status", kind) + " ORDER BY id DESC LIMIT ?",
            ("key", "at", "category", "provider", "detail", "count"), limit)]
    if source in {None, "catalogs"}:
        rows += [{**row, "key": f"catalog:{row['key']}", "source": "catalogs"} for row in await asyncio.to_thread(
            _local_journal, catalog_path, "SELECT id,at,action,provider FROM event WHERE "
            + _filter("action", kind) + " ORDER BY id DESC LIMIT ?", ("key", "at", "category", "provider"), limit)]
    rows.sort(key=lambda row: stamp(row["at"]), reverse=True)
    page = rows[offset:offset + JOURNAL_PAGE]
    return {"items": [{**row, "kind": KIND_OF.get(row["category"], "work")} for row in page],
            "more": len(rows) > offset + JOURNAL_PAGE}


def insights_router(get_db, web_path=None, coordinator=None, catalog_path=None):
    router = APIRouter(prefix="/api/group-search", tags=["Parser V3"])
    DB = Annotated[object, Depends(get_db)]

    @router.get("/presets/{preset_id}/insights")
    async def insights(preset_id: int, db: DB, since: Annotated[datetime | None, Query()] = None,
                       until: Annotated[datetime | None, Query()] = None):
        preset = await db.get(GroupSearchPreset, preset_id)
        if preset is None:
            from fastapi import HTTPException
            raise HTTPException(404, "Запис не знайдено")
        instant = utc_now()
        if preset_id not in _state["synced"]:
            await sync_ledger(db, preset_id, instant)
            # sync_ledger виконує rollback і commit: вони позначають пресет застарілим, а ліниве дочитування
            # атрибута в async-коді дає MissingGreenlet. Перечитуємо пресет явно й асинхронно.
            preset = await db.get(GroupSearchPreset, preset_id, populate_existing=True)
        start = stamp(since) if since else instant - timedelta(hours=24)
        end = stamp(until) if until else None
        mode = mode_for(preset.options)
        result = {
            "growth": await growth(db, preset_id, instant, start, end),
            "native": {window: await native_statistics(db, preset_id, mode, instant - delta)
                       for window, delta in (("h1", timedelta(hours=1)), ("h24", timedelta(hours=24)))},
            "strategy": await strategy(db, preset),
            "load": await load_status(db),
            "sources": await asyncio.to_thread(sources_summary, web_path) if web_path else {"items": []},
            "health": _state["health"], "checked_at": _state["checked_at"].isoformat() if _state["checked_at"] else None,
        }
        result["native"]["period"] = await native_statistics(db, preset_id, mode, start)
        await db.rollback()
        return result

    @router.get("/journal")
    async def journal(db: DB, source: Literal["telegram", "web", "bot", "catalogs", "verification"] | None = None,
                      kind: Literal["launch", "limit", "quota", "error", "warning", "work"] | None = None,
                      offset: Annotated[int, Query(ge=0, le=JOURNAL_DEPTH)] = 0):
        return await read_journal(db, web_path, catalog_path, source, kind, offset)

    @router.get("/health")
    async def health(db: DB):
        return {"checked_at": _state["checked_at"].isoformat() if _state["checked_at"] else None,
                "checks": await diagnose(db, coordinator, heal=False, web_path=web_path)}

    return router

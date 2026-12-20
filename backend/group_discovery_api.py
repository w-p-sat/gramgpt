import asyncio
import json
import os
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.sqlite import insert
from starlette.responses import Response, StreamingResponse

from automation_control import account_restricted, automation_allowed
from group_catalog_filters import CatalogExport, CatalogQuery, filter_catalog, tri_state
from group_discovery_models import AUTOMATIC_PRESET, NATIVE_BATCH, NATIVE_CONTINUOUS, SEARCH_BOT, WEB_VERIFICATION, DiscoveredGroup, GroupSearchEvent, GroupSearchMatch, GroupSearchPreset, GroupSearchRun, NativeSearchHistory
from group_discovery_service import ACTIVE, SearchFilters, SearchOptions, add_event, eligible_account, hand_over, manual_pool, latest_native_batch, native_observations, new_run, normalized, pool_account, now, rank_parser_accounts
from models import CoordinatorRestriction, CoordinatorTask, RecruitingSourcePolicy, TelegramAccount, TelegramChat, TelegramSourcePermission
from parser_catalog import CATALOG, iter_target_catalog, search as search_catalog, statistics as catalog_statistics
from parser_exports import MEDIA_TYPES, csv_line, stream_xlsx
from parser_service import write_transaction
from parser_geography import group_country
from parser_insights import register_inventory
from parser_native_plan import NATIVE_BATCH_SIZE, mode_for, native_plan
from parser_telegram_load import load_status, shared_pause
from parser_targets import TARGET_GROUPS, TargetCriteria, assess
from parser_web_providers import PROVIDERS
from parser_web_search import WEB_DB, candidate_audit, connect, configure as configure_web, observed_sources, preset_options, queries as web_queries, read_web_findings, status as web_status, verification_accounts, verification_owners
from parser_web_providers import USERNAME

GroupView = Literal["open", "all", "closed", "review", "unavailable"]
Sort = Literal["recent", "title", "members"]


class Selection(BaseModel):
    ids: list[int] = Field(default_factory=list, max_length=500)
    all_filtered: bool = False
    view: GroupView = "open"
    q: str = Field("", max_length=120)


class Batch(Selection):
    account_id: int | None = Field(None, gt=0)
    confirmed: bool = False


class ExportSelection(Selection):
    all_filtered: bool | None = None
    confirmed_only: bool = False


class PresetData(SearchOptions):
    account_id: int | None = Field(None, gt=0)
    name: str = Field(min_length=1, max_length=120, pattern=r"\S")
    interval_minutes: int | None = Field(None, ge=60, le=43200)

    @model_validator(mode="after")
    def validate_preset(self):
        if self.interval_minutes and self.account_id is None:
            raise ValueError("Для пошуку за розкладом потрібен акаунт")
        if self.target and any(not 1 <= cap <= PROVIDERS[key][1] for key, cap in self.target.providers.items()):
            raise ValueError("Квота виходить за межі джерела")
        if self.target and not (self.target.keywords or self.target.categories):
            raise ValueError("Додайте цільові категорії або ключові слова")
        if self.target and self.target.verify_writing and self.target.account_rights and not self.account_id:
            raise ValueError("Виберіть акаунт, права якого потрібно перевіряти")
        return self


class TargetVerification(BaseModel):
    username: str = Field(min_length=5, max_length=32)
    account_id: int | None = Field(None, gt=0)


class UsernameExport(BaseModel):
    scope: Literal["all", "preset", "filter", "selected", "period", "last_24h", "unconfirmed"] = "preset"
    q: str = Field("", max_length=160)
    selected: list[str] = Field(default_factory=list)
    since: datetime | None = None
    until: datetime | None = None
    preview: bool = False


def criteria(view, q):
    ranked = select(DiscoveredGroup.id, func.row_number().over(
        partition_by=func.lower(DiscoveredGroup.username),
        order_by=(DiscoveredGroup.checked_at.desc(), DiscoveredGroup.id.desc()),
    ).label("position")).where(DiscoveredGroup.username.is_not(None)).subquery()
    filters = [DiscoveredGroup.id.not_in(select(ranked.c.id).where(ranked.c.position > 1))]
    if view == "open":
        filters.extend((DiscoveredGroup.status.in_(("open", "limited")), DiscoveredGroup.kind != "channel"))
    elif view != "all":
        filters.append(DiscoveredGroup.status == view)
    if q.strip():
        key = normalized(q).removeprefix("https://t.me/").removeprefix("http://t.me/").removeprefix("t.me/").removeprefix("@").rstrip("/")
        filters.append(or_(DiscoveredGroup.search_title.contains(normalized(q), autoescape=True),
                           DiscoveredGroup.username.icontains(key, autoescape=True), DiscoveredGroup.id == int(key)
                           if key.lstrip("-").isascii() and key.lstrip("-").isdigit() and len(key) < 19 else False))
    return filters


def chosen(selection):
    filters = criteria(selection.view, selection.q)
    if selection.all_filtered or (selection.all_filtered is None and not selection.ids):
        return filters
    return [*filters, DiscoveredGroup.id.in_(selection.ids)]


def group_data(row):
    return {
        "online_count": None, **(row.metadata_json or {}),
        "id": row.id, "username": row.username, "title": row.title, "description": row.description,
        "kind": row.kind, "status": row.status, "members": row.members,
        "language": row.language, "geography": row.geography,
        "first_seen_at": row.first_seen_at, "checked_at": row.checked_at,
    }


def run_data(row):
    return {
        "id": row.id, "account_id": row.account_id, "queries": row.queries, "filters": row.filters, "status": row.status,
        "position": row.position, "started_at": row.started_at, "finished_at": row.finished_at, "counters": row.counters,
        "recheck": row.recheck, "candidate_verification": bool(row.filters.get(WEB_VERIFICATION)),
        "elapsed_seconds": max(0, int(((datetime.fromisoformat(row.finished_at) if row.finished_at else now())
                                      - datetime.fromisoformat(row.started_at)).total_seconds())),
    }


def native_queue_count(path, tokens):
    if not path.exists():
        return 0
    placeholders = ",".join("?" for _ in tokens)
    with closing(connect(path)) as db:
        return db.execute(f"""SELECT count(DISTINCT d.fingerprint) FROM web_target_decision d
            JOIN request r ON r.id=d.request_id WHERE d.criteria='native-queue'
            AND r.cycle IN ({placeholders})""", tokens).fetchone()[0]


def preset_data(row):
    return {"id": row.id, "name": row.name, **row.options, "interval_minutes": row.interval_minutes, "next_at": row.next_at}


async def require_account(db, account_id):
    if not account_id or not await eligible_account(db, account_id):
        raise HTTPException(409, "Потрібен доступний підключений Telegram-акаунт")


async def require_idle(db):
    if await db.scalar(select(GroupSearchRun.id).where(GroupSearchRun.status.in_(ACTIVE)).limit(1)):
        raise HTTPException(409, "Спочатку заверште або зупиніть поточний пошук")


async def lookup(db, model, key):
    row = await db.get(model, key)
    if row is None:
        raise HTTPException(404, "Запис не знайдено")
    return row


EXPORT_FIELDS = (
    "id", "title", "username", "link", "kind", "members", "description", "language", "geography", "status",
    "text", "photo", "video", "document", "link_previews", "account_text", "account_photo", "account_video",
    "account_document", "account_link_previews", "checked_account_id", "online_count", "slow_mode", "membership_required",
    "admins_only", "advertising_allowed", "first_seen_at", "checked_at", "topic", "origins",
)


INVENTORY_TTL = 60
# Polling pages reuse a catalog this young even while search keeps changing the data.
INVENTORY_MIN_AGE = 15
INVENTORY_DETAILS = {"category", "description", "city", "city_names", "target_topics"}


def group_discovery_router(get_db, web_path=None, *, get_settings=None):
    router = APIRouter(prefix="/api/group-search", tags=["Group Search"])
    DB = Annotated[object, Depends(get_db)]

    def web_database():
        return web_path if web_path is not None else WEB_DB

    @router.get("/catalog")
    async def catalog(db: DB, q: Annotated[str, Query(max_length=160)] = "",
                      language: Annotated[str | None, Query(max_length=16)] = None,
                      country: Annotated[str | None, Query(max_length=80)] = None,
                      topic: Annotated[str | None, Query(max_length=120)] = None,
                      min_members: Annotated[int | None, Query(ge=0)] = None,
                      max_members: Annotated[int | None, Query(ge=0)] = None,
                      offset: Annotated[int, Query(ge=0)] = 0,
                      limit: Annotated[int, Query(ge=1, le=100)] = 25):
        if min_members is not None and max_members is not None and min_members > max_members:
            raise HTTPException(422, "Некоректний діапазон учасників")
        items = await asyncio.to_thread(search_catalog, CATALOG, q, language=language, country=country,
                                        topic=topic, min_members=min_members, max_members=max_members,
                                        limit=limit, offset=offset)
        if items:
            usernames = [item["username"] for item in items]
            checked = await db.scalars(select(DiscoveredGroup).where(
                func.lower(DiscoveredGroup.username).in_(usernames),
            ).order_by(DiscoveredGroup.checked_at, DiscoveredGroup.id))
            by_name = {row.username.lower(): row for row in checked}
            for item in items:
                row = by_name.get(item["username"])
                if row and item["telegram_id"] in (None, row.id):
                    item["verification"] = {
                        "checked_at": row.checked_at, "status": row.status,
                        "text": row.metadata_json.get("rights", {}).get("text"),
                        "account_text": row.metadata_json.get("account_rights", {}).get("text"),
                        "account_id": row.metadata_json.get("checked_account_id"),
                    }
        return {"items": items}

    @router.get("/catalog/stats")
    async def catalog_stats():
        return await asyncio.to_thread(catalog_statistics, CATALOG)

    @router.get("/telegram-load")
    async def telegram_load(db: DB):
        return await load_status(db)

    # Building the target catalog re-assesses every known group (seconds of CPU on a small PC).
    # Pages poll it; a short-lived copy per preset settings serves them without rebuilding.
    inventory_cache = {}
    query_cache = {}
    building = asyncio.Lock()

    async def target_inventory(preset_id, db, view, q, exact=False):
        """One build serves every view; simultaneous requests wait for it instead of repeating the same work.

        Exports ask for exact data; the page itself may show a list up to INVENTORY_MIN_AGE old.
        """
        preset = await lookup(db, GroupSearchPreset, preset_id)
        settings = json.dumps(preset.options, sort_keys=True, ensure_ascii=False)
        async with building:
            version = await inventory_version(db)
            cached = inventory_cache.get(preset_id)
            if not cached or not fresh(cached, settings, version) or exact and cached[2] != version:
                items, counts = await build_inventory(preset, db)
                if len(inventory_cache) > 8:
                    inventory_cache.clear()
                cached = inventory_cache[preset_id] = (asyncio.get_running_loop().time(), settings, version, items, counts)
        items, counts = cached[3], dict(cached[4])
        if view is None and not q:
            return list(items), counts
        wanted = {"target": TARGET_GROUPS, "unconfirmed": ("candidate", "review")}.get(view, (view,))
        needle = normalized(q)
        return [{key: value for key, value in item.items() if view is None or key not in INVENTORY_DETAILS}
                for item in items if (view is None or item["category"] in wanted)
                and needle in normalized(f"{item['username'] or ''} {item['title'] or ''} {item['description'] or ''}")], counts

    def fresh(cached, settings, version):
        """Same preset settings, and either unchanged data or rebuilt less than INVENTORY_MIN_AGE ago."""
        age = asyncio.get_running_loop().time() - cached[0]
        return cached[1] == settings and age < INVENTORY_TTL and (cached[2] == version or age < INVENTORY_MIN_AGE)

    async def inventory_version(db):
        """Changes whenever groups, run outcomes or the web and catalog databases change."""
        groups = (await db.execute(select(func.count(), func.max(DiscoveredGroup.checked_at),
                                          func.max(DiscoveredGroup.first_seen_at)))).one()
        runs = (await db.execute(select(func.max(GroupSearchRun.id), func.sum(GroupSearchRun.position)))).one()
        files = []
        for path in (web_database(), CATALOG):
            for suffix in ("", "-wal"):
                try:
                    files.append(os.stat(f"{path}{suffix}").st_mtime_ns)
                except OSError:
                    files.append(None)
        return (*groups, *runs, *files)

    async def build_inventory(preset, db):
        target = TargetCriteria.model_validate(preset.options.get("target") or {"keywords": preset.options["queries"]})
        filters, account = preset.options.get("filters", {}), preset.options.get("account_id")
        saved = await db.scalars(select(DiscoveredGroup).where(DiscoveredGroup.username.is_not(None))
                                 .order_by(DiscoveredGroup.checked_at, DiscoveredGroup.id))
        groups = {row.username.lower(): row for row in saved}
        by_id = {row.id: row for row in groups.values()}
        terminal = await target_rejections(db)
        allowed = set(await db.scalars(select(RecruitingSourcePolicy.telegram_chat_id).join(
            TelegramSourcePermission,
            (TelegramSourcePermission.telegram_chat_id == RecruitingSourcePolicy.telegram_chat_id)
            & (TelegramSourcePermission.operation == "recruiting_publication"),
        ).where(TelegramSourcePermission.allowed.is_(True))))
        accumulated = await asyncio.to_thread(target_rows, CATALOG, web_database(), target, filters)
        sources = await asyncio.to_thread(observed_sources, web_database())
        names = {item.get("username") for item in accumulated}
        accumulated.extend({"username": name, "telegram_id": group.id} for name, group in groups.items() if name not in names)
        counts = dict.fromkeys(("confirmed", "manual_access", "candidate", "review", "irrelevant", "rejected"), 0)
        items, identities = [], set()
        for item in accumulated:
            username = item.get("username")
            group = by_id.get(item.get("telegram_id")) or groups.get(username)
            if group:
                if item.get("telegram_id") not in (None, group.id):
                    group = None
                else:
                    evidence = {**item, **group.metadata_json, "username": group.username, "kind": group.kind,
                                "language": group.language or item.get("language"), "country": group.geography or item.get("country"),
                                "status": group.status, "title": group.title, "description": group.description or item.get("description"),
                                "members": group.members if group.members is not None else item.get("members")}
                    item.update(evidence, telegram_id=group.id, checked_at=group.checked_at, first_seen_at=group.first_seen_at)
            identity = ("id", group.id) if group else ("name", username or item["fingerprint"])
            if identity in identities:
                continue
            identities.add(identity)
            if not group and username in terminal:
                category, reason = "rejected", terminal[username]
            elif not group and item.get("web_finding"):
                category, reason = item["web_finding"]["category"], item["web_finding"]["reason"]
            elif group or not item.get("audit_category"):
                category, reason = assess(item, target, filters, checked=bool(group), account_id=account)
            else:
                category, reason = item["audit_category"], item["audit_reason"]
            counts[category] += 1
            items.append({"key": ":".join(map(str, identity)), "username": item.get("username"),
                          "title": item.get("title"), "members": item.get("members"),
                          "kind": item.get("kind"), "reason": reason, "checked_at": item.get("checked_at"),
                          "first_seen_at": item.get("first_seen_at"), "language": item.get("language"),
                          "country": group_country(item, target.countries), "topic": item.get("topic"),
                          "public_access": item.get("public_access"), "is_member": item.get("is_member"),
                          "history_readable": item.get("history_readable"),
                          "join_to_send": item.get("join_to_send"), "join_request": item.get("join_request"),
                          "verification_source": "telegram" if group else item.get("web_source"),
                          "verification_url": None if group else item.get("web_source_url"),
                          "sources": sorted({origin["source"] for origin in item.get("origins", []) if origin.get("source")}
                                            | sources.get(username, set())),
                          "text": (item.get("rights") or {}).get("text"), "publication": bool(group and group.id in allowed),
                          "category": category, "description": item.get("description"), "city": item.get("city"),
                          "city_names": target.cities, "target_topics": target.categories})
        return items, counts

    register_inventory(target_inventory)

    @router.get("/presets/{preset_id}/catalog")
    async def target_catalog(preset_id: int, db: DB,
                             view: Literal["target", "confirmed", "manual_access", "candidate", "review", "irrelevant", "rejected"] = "target",
                             q: Annotated[str, Query(max_length=160)] = "",
                             offset: Annotated[int, Query(ge=0)] = 0,
                             limit: Annotated[int, Query(ge=1, le=100)] = 25,
                             sort: Literal["recent", "title", "members"] = "recent"):
        items, counts = await target_inventory(preset_id, db, view, q)
        items.sort(key={"recent": lambda item: item["checked_at"] or "",
                        "title": lambda item: normalized(item["title"] or item["username"] or ""),
                        "members": lambda item: item["members"] if item["members"] is not None else -1}[sort],
                   reverse=sort != "title")
        instant = now()
        since = instant - timedelta(days=1)
        today = instant.replace(hour=0, minute=0, second=0, microsecond=0)
        created = [utc_value(datetime.fromisoformat(item["first_seen_at"])) for item in items
                   if view in {"target", *TARGET_GROUPS} and item["first_seen_at"]]
        per_source = {}
        if view in {"target", *TARGET_GROUPS}:
            for item in items:
                for source in item["sources"]:
                    per_source[source] = per_source.get(source, 0) + 1
        return {"items": items[offset:offset + limit], "total": len(items), "counts": counts,
                "new_today_utc": sum(value >= today for value in created),
                "new_24h": sum(value >= since for value in created), "by_source": per_source}

    @router.post("/presets/{preset_id}/catalog/query")
    async def query_target_catalog(preset_id: int, data: CatalogQuery, db: DB):
        inventory, _ = await target_inventory(preset_id, db, None, "")
        key = (preset_id, data.model_dump_json(exclude={"offset", "limit"}))
        settings = (await lookup(db, GroupSearchPreset, preset_id)).options
        settings = json.dumps(settings, sort_keys=True, ensure_ascii=False)
        version = await inventory_version(db)
        await db.rollback()
        cached = query_cache.get(key)
        if cached and fresh(cached, settings, version):
            items, counts, facets = cached[3]
        else:
            items, counts, facets = await asyncio.to_thread(filter_catalog, inventory, data, facets=True)
            if len(query_cache) > 8:
                query_cache.clear()
            query_cache[key] = (asyncio.get_running_loop().time(), settings, version, (items, counts, facets))
        return {"items": items[data.offset:data.offset + data.limit], "total": len(items),
                "counts": counts, "facets": facets}

    @router.post("/presets/{preset_id}/catalog/export/{format}")
    async def export_target_catalog(preset_id: int, format: Literal["txt", "csv"], data: CatalogExport, db: DB):
        inventory, _ = await target_inventory(preset_id, db, None, "", exact=True)
        await db.rollback()
        items, _, _ = await asyncio.to_thread(filter_catalog, inventory, data)
        if not items:
            return Response(status_code=204)
        headers = {"Content-Disposition": f'attachment; filename="telegram-groups.{format}"'}
        if format == "txt":
            return StreamingResponse(
                (f"@{item['username']}\n" if item["username"] else f"{item['key']}\n" for item in items),
                media_type="text/plain", headers=headers,
            )
        columns = (
            ("key", "Ідентифікатор"), ("username", "Ім’я Telegram"), ("title", "Назва"),
            ("category", "Категорія"), ("country", "Країна"), ("cities", "Місто"),
            ("topics", "Тематика"), ("language", "Мова"), ("members", "Учасники"),
            ("first_seen_at", "Знайдено"), ("checked_at", "Перевірено"), ("sources", "Джерела"),
            ("public_access", "Публічність"), ("history_readable", "Читання історії"),
            ("text", "Надсилання тексту"), ("join_to_send", "Вступ для надсилання"),
            ("join_request", "Заявка на вступ"),
        )

        def lines():
            yield "\ufeff" + csv_line(label for _, label in columns)
            for item in items:
                values = {**item, **{key: ", ".join(item[key]) for key in ("cities", "topics", "sources")}}
                for key in ("public_access", "history_readable", "text", "join_to_send", "join_request"):
                    values[key] = {"yes": "Так", "no": "Ні", "unknown": "Невідомо"}[tri_state(item[key])]
                values["category"] = {
                    "confirmed": "Підтверджені", "manual_access": "Ручний доступ", "candidate": "Кандидати",
                    "review": "На розгляді", "irrelevant": "Нерелевантні", "rejected": "Відхилені",
                }[item["category"]]
                yield csv_line(values[key] for key, _ in columns)

        return StreamingResponse(lines(), media_type=MEDIA_TYPES["csv"], headers=headers)

    @router.post("/presets/{preset_id}/usernames")
    async def export_usernames(preset_id: int, data: UsernameExport, db: DB):
        timeframe = None
        if data.scope == "period":
            if not data.since or not data.until or utc_value(data.since) >= utc_value(data.until):
                raise HTTPException(422, "Вкажіть початок і кінець періоду")
            timeframe = utc_value(data.since), utc_value(data.until)
        elif data.scope == "last_24h":
            end = now()
            timeframe = end - timedelta(hours=24), end
        preset_ids = list(await db.scalars(select(GroupSearchPreset.id).order_by(GroupSearchPreset.id))) if data.scope == "all" else [preset_id]
        selected = set(data.selected)
        rows = []
        view = "unconfirmed" if data.scope == "unconfirmed" else "target"
        for identifier in preset_ids:
            inventory, _ = await target_inventory(identifier, db, view, data.q if data.scope == "filter" else "", exact=True)
            rows.extend(item for item in inventory if
                        (data.scope != "selected" or item["key"] in selected) and
                        (timeframe is None or item["first_seen_at"] and
                         timeframe[0] <= utc_value(datetime.fromisoformat(item["first_seen_at"])) < timeframe[1]))
        names = export_names(rows)
        if data.preview:
            return {"count": len(names)}
        if not names:
            return Response(status_code=204)
        filename = "telegram-unconfirmed-candidates.txt" if view == "unconfirmed" else "telegram-usernames.txt"
        return Response("".join(f"@{name}\n" for name in names), media_type="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @router.get("/runs")
    async def runs(db: DB, offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=50)] = 15,
                   preset_id: Annotated[int | None, Query(gt=0)] = None, active_only: bool = False):
        query = select(GroupSearchRun)
        if preset_id is not None:
            query = query.where(func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET) == preset_id,
                                func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_(None))
        if active_only:
            query = query.where(GroupSearchRun.status.in_(ACTIVE))
        rows = await db.scalars(query.order_by(GroupSearchRun.id.desc()).offset(offset).limit(limit))
        return [run_data(row) for row in rows]

    @router.get("/runs/{run_id}/events")
    async def events(run_id: int, db: DB, offset: Annotated[int, Query(ge=0)] = 0):
        rows = await db.scalars(select(GroupSearchEvent).where(GroupSearchEvent.run_id == run_id)
                                .order_by(GroupSearchEvent.id.desc()).offset(offset).limit(50))
        return [{"position": row.position, "category": row.category, "at": row.at} for row in rows]

    @router.get("/presets/{preset_id}/search-summary")
    async def search_summary(preset_id: int, db: DB):
        preset = await lookup(db, GroupSearchPreset, preset_id)
        runs = await latest_native_batch(db, preset_id)
        if not runs:
            return None
        identities = set()
        for run in runs:
            identities.update(await native_observations(db, run))
        groups = list(await db.scalars(select(DiscoveredGroup).where(DiscoveredGroup.id.in_(identities))))
        target = TargetCriteria.model_validate(preset.options.get("target") or {"keywords": preset.options["queries"]})
        filters = preset.options.get("filters", {})
        verdicts = [assess({**group.metadata_json, "title": group.title, "username": group.username,
                            "kind": group.kind, "status": group.status, "description": group.description,
                            "language": group.language, "country": group.geography, "members": group.members},
                           target, filters, checked=True, account_id=preset.options.get("account_id"))[0]
                    for group in groups]
        tokens = [f"native:{run.id}:{run.started_at}" for run in runs]
        queued = await asyncio.to_thread(native_queue_count, web_database(), tokens)
        status = next((state for state in ("running", "paused", "stopped")
                       if any(run.status == state for run in runs)), "completed")
        wait_reason, next_check_at = None, None
        if status == "running":
            instant = now()
            running = [run for run in runs if run.status == "running"]
            if not await db.scalar(select(automation_allowed())):
                wait_reason = "coordinator_paused"
            elif paused_until := await shared_pause(db):
                wait_reason, next_check_at = "flood_wait", paused_until.isoformat()
            elif all(run.counters.get("waiting_reason") == "no_new_queries" for run in running):
                wait_reason = "no_new_queries"
            elif all(run.counters.get("retry_not_before", "") > instant.isoformat() for run in running):
                wait_reason = "connection_retry"
            if wait_reason in {"no_new_queries", "connection_retry"}:
                # The automatic refill or retry checks again at this time.
                next_check_at = min((run.counters["retry_not_before"] for run in running
                                     if run.counters.get("retry_not_before")), default=None)
            elif wait_reason is None and all([await db.scalar(select(account_restricted(run.account_id, instant.replace(tzinfo=None))))
                      for run in running]):
                wait_reason = "account_cooldown"
                until = await db.scalar(select(func.min(CoordinatorRestriction.retry_at)).where(
                    CoordinatorRestriction.scope == "account", CoordinatorRestriction.recovered_at.is_(None),
                    CoordinatorRestriction.subject_id.in_([run.account_id for run in running])))
                next_check_at = until.replace(tzinfo=timezone.utc).isoformat() if until else None
        elif status == "completed" and any(run.counters.get("waiting_reason") for run in runs):
            wait_reason = "no_new_queries"
            next_check_at = preset.next_at
        history = await db.scalar(select(func.count()).select_from(NativeSearchHistory).where(
            NativeSearchHistory.preset_id == preset_id, NativeSearchHistory.mode == mode_for(preset.options),
        ))
        end = now() if status in ACTIVE else datetime.fromisoformat(max(
            (run.finished_at or run.started_at) for run in runs))
        observed = [metric["telegram"] for run in runs for metric in run.counters.get("query_metrics", {}).values()
                    if "telegram" in metric]
        return {
            "status": status, "batches": [{"id": run.id, "status": run.status} for run in runs],
            "completed": sum(run.position for run in runs), "total": sum(len(run.queries) for run in runs),
            "waiting_reason": wait_reason, "next_check_at": next_check_at, "history_queries": history,
            "remaining_queries": sum(len(run.queries) - run.position for run in runs),
            "skipped_queries": sum(run.counters.get("skipped_queries", 0) for run in runs),
            "filtered_queries": sum(run.counters.get("filtered_queries", 0) for run in runs),
            "new_confirmed": sum(metric.get("confirmed_new", 0) for run in runs
                                 for metric in run.counters.get("query_metrics", {}).values()),
            "new_groups": sum(run.counters.get("new", 0) for run in runs),
            "elapsed_seconds": int((end - datetime.fromisoformat(runs[0].started_at)).total_seconds()),
            "unique": len(identities), "duplicates": sum(run.counters.get("duplicates", 0) for run in runs),
            "targets": sum(verdict in TARGET_GROUPS for verdict in verdicts),
            "rejected": sum(verdict in {"irrelevant", "rejected"} for verdict in verdicts), "queued": queued,
            "telegram_diagnostics": {"queries": len(observed), **{
                key: sum(row.get(key, 0) for row in observed)
                for key in ("returned", "excluded", "cached", "owned_elsewhere", "filtered")
            }} if observed else None,
        }

    @router.post("/runs", status_code=201)
    async def start(data: SearchOptions, db: DB):
        await write_transaction(db)
        await require_idle(db)
        await require_account(db, data.account_id)
        row = await new_run(db, data)
        await db.commit()
        return run_data(row)

    @router.post("/runs/{run_id}/{action}")
    async def control(run_id: int, action: Literal["pause", "resume", "stop", "repeat"], db: DB):
        await write_transaction(db)
        row = await lookup(db, GroupSearchRun, run_id)
        if row.filters.get(WEB_VERIFICATION):
            raise HTTPException(409, "Керуйте цим запуском у блоці «Перевірка кандидатів»")
        successor = row.account_id
        if action in ("repeat", "resume"):
            # A manual run whose account left the parser choice continues on a chosen available account.
            successor = await pool_account(db, row, await manual_pool(web_database()))
            if successor is None:
                raise HTTPException(409, "Немає вибраного доступного акаунта парсера: акаунт запуску прибрано з вибору")
        if action == "repeat":
            await require_idle(db)
            await require_account(db, successor)
            options = SearchOptions(account_id=successor, queries=row.queries, filters=row.filters)
            row = await new_run(db, options, recheck_ids=row.recheck_ids)
        else:
            expected = {"pause": ("running",), "resume": ("paused",), "stop": ACTIVE}
            if row.status not in expected[action]:
                raise HTTPException(409, "Дія недоступна для поточного стану")
            if action == "resume":
                if successor != row.account_id:
                    hand_over(db, row, successor)
                await require_account(db, row.account_id)
            row.status = {"pause": "paused", "resume": "running", "stop": "stopped"}[action]
            if action == "stop":
                row.finished_at = now().isoformat()
            if row.task_id and action in ("pause", "stop"):
                task = await db.get(CoordinatorTask, row.task_id)
                if task and task.status == "pending":
                    task.status, task.finished_at = "failed", now().replace(tzinfo=None)
                    row.task_id = None
            add_event(db, row, row.status)
        await db.commit()
        return run_data(row)

    @router.get("/groups")
    async def groups(db: DB, view: GroupView = "open", q: Annotated[str, Query(max_length=120)] = "",
                     sort: Sort = "recent", offset: Annotated[int, Query(ge=0)] = 0,
                     limit: Annotated[int, Query(ge=1, le=100)] = 25):
        filters = criteria(view, q)
        order = {"recent": DiscoveredGroup.checked_at.desc(), "title": DiscoveredGroup.title,
                 "members": DiscoveredGroup.members.desc()}[sort]
        total = await db.scalar(select(func.count()).select_from(DiscoveredGroup).where(*filters))
        rows = await db.scalars(select(DiscoveredGroup).where(*filters).order_by(order, DiscoveredGroup.id).offset(offset).limit(limit))
        return {"total": total, "items": [group_data(row) for row in rows]}

    @router.get("/groups/{group_id}")
    async def detail(group_id: int, db: DB):
        row = await lookup(db, DiscoveredGroup, group_id)
        queries = await db.scalars(select(GroupSearchMatch.query).where(GroupSearchMatch.group_id == group_id)
                                   .order_by(GroupSearchMatch.query).limit(500))
        return {**group_data(row), "queries": list(queries)}

    @router.post("/batch/{action}")
    async def batch(action: Literal["delete", "clear", "catalog", "recheck"], data: Batch, db: DB):
        await write_transaction(db)
        filters = chosen(data)
        if action in ("delete", "clear"):
            if not data.confirmed:
                raise HTTPException(409, "Підтвердьте видалення")
            await require_idle(db)
            result = await db.execute(delete(DiscoveredGroup).where(*(filters if action == "delete" else [])))
            await db.commit()
            return {"count": result.rowcount}
        if action == "catalog":
            statement = insert(TelegramChat).from_select(
                ["telegram_chat_id", "title", "username", "chat_type", "observed_at"],
                select(DiscoveredGroup.id, DiscoveredGroup.title, DiscoveredGroup.username, DiscoveredGroup.kind, func.current_timestamp())
                .where(*filters, DiscoveredGroup.id.is_not(None)),
            ).on_conflict_do_nothing(index_elements=[TelegramChat.telegram_chat_id])
            result = await db.execute(statement)
            await db.commit()
            return {"count": result.rowcount}
        await require_idle(db)
        await require_account(db, data.account_id)
        targets = (await db.execute(select(DiscoveredGroup.id, DiscoveredGroup.username)
                   .where(*filters, DiscoveredGroup.username.is_not(None)).order_by(DiscoveredGroup.id).limit(101))).all()
        if not targets or len(targets) > 100:
            raise HTTPException(422, "Виберіть від 1 до 100 груп із публічним іменем")
        row = await new_run(db, SearchOptions(account_id=data.account_id, queries=[name for _, name in targets],
                            filters=SearchFilters(open_only=False, available_only=False)), recheck_ids=[key for key, _ in targets])
        await db.commit()
        return run_data(row)

    @router.post("/export/{format}")
    async def export(format: Literal["txt", "csv", "xlsx"], data: ExportSelection, db: DB):
        async def rows():
            filters = chosen(data)
            if data.confirmed_only:
                filters.extend((
                    DiscoveredGroup.status.in_(("open", "limited")), DiscoveredGroup.kind.in_(("group", "supergroup")),
                    DiscoveredGroup.username.is_not(None),
                    func.json_extract(DiscoveredGroup.metadata_json, "$.rights.text") == 1,
                    func.json_extract(DiscoveredGroup.metadata_json, "$.account_rights.text") == 1,
                ))
            result = await db.stream_scalars(select(DiscoveredGroup).where(*filters).order_by(DiscoveredGroup.id)
                                             .execution_options(yield_per=250))
            async for row in result:
                value = group_data(row)
                yield {**value, "topic": value.get("topic"), "origins": json.dumps(value.get("origins", []), ensure_ascii=False),
                       **value["rights"], **{f"account_{key}": right for key, right in value["account_rights"].items()}}

        async def text_rows():
            if format == "csv":
                yield "\ufeff" + csv_line(EXPORT_FIELDS)
            async for row in rows():
                if format == "csv":
                    yield csv_line(row.get(key) for key in EXPORT_FIELDS)
                elif row["link"]:
                    if row["origins"] != "[]":
                        yield "# " + row["origins"] + "\n"
                    yield row["link"] + "\n"

        stream = stream_xlsx(rows(), EXPORT_FIELDS, sheet_name="Групи") if format == "xlsx" else text_rows()
        return StreamingResponse(stream, media_type=MEDIA_TYPES.get(format, "text/plain; charset=utf-8"),
                                 headers={"Content-Disposition": f'attachment; filename="telegram-groups.{format}"'})

    @router.get("/presets")
    async def presets(db: DB):
        rows = await db.scalars(select(GroupSearchPreset).order_by(GroupSearchPreset.name).limit(100))
        return [preset_data(row) for row in rows]

    async def save_preset(db, data, preset_id=None):
        await write_transaction(db)
        row = await lookup(db, GroupSearchPreset, preset_id) if preset_id else None
        duplicate = await db.scalar(select(GroupSearchPreset.id).where(GroupSearchPreset.name == data.name.strip()))
        if duplicate is not None and (row is None or duplicate != row.id):
            raise HTTPException(409, "Заготовка з такою назвою вже існує")
        if row is None and await db.scalar(select(func.count()).select_from(GroupSearchPreset)) >= 100:
            raise HTTPException(409, "Досягнуто ліміт заготовок")
        if row is None:
            row = GroupSearchPreset()
            db.add(row)
        assignments = (row.options or {}).get("account_assignments")
        row.name = data.name.strip()
        row.options = data.model_dump(exclude={"name", "interval_minutes"})
        if assignments is not None:
            row.options["account_assignments"] = assignments
        if data.target:
            row.options["filters"]["check_rights"] = data.target.verify_writing
            generated = [value.removeprefix("site:t.me ")[:160].strip() for value in web_queries(
                {"target": data.target.model_dump()})]
            row.options["queries"] = list(dict.fromkeys(value for value in generated if len(value) >= 2)) or data.queries
        row.interval_minutes = data.interval_minutes
        row.next_at = (now() + timedelta(minutes=data.interval_minutes)).isoformat() if data.interval_minutes else None
        path = web_database()
        if preset_id and path.exists():
            current = (await asyncio.to_thread(web_status, path))["options"]
            if current.get("preset_id") == preset_id:
                try:
                    await asyncio.to_thread(configure_web, preset_options(current, row), path, selection=True)
                except ValueError as error:
                    raise HTTPException(409, str(error)) from error
        await db.commit()
        return preset_data(row)

    @router.post("/presets", status_code=201)
    async def add_preset(data: PresetData, db: DB):
        return await save_preset(db, data)

    @router.put("/presets/{preset_id}")
    async def update_preset(preset_id: int, data: PresetData, db: DB):
        return await save_preset(db, data, preset_id)

    @router.post("/presets/{preset_id}/run", status_code=201)
    async def run_preset(preset_id: int, db: DB, coordinated: bool = False, continuous: bool = False):
        await write_transaction(db)
        preset = await lookup(db, GroupSearchPreset, preset_id)
        if (preset.options.get("target") or {}).get("telegram_search") == "disabled":
            raise HTTPException(409, "Внутрішній пошук Telegram вимкнено у пресеті")
        options = preset.options
        account = options.get("account_id")
        if coordinated:
            path = web_database()
            current = (await asyncio.to_thread(web_status, path))["options"] if path.exists() else {}
            if current.get("preset_id") != preset_id:
                raise HTTPException(409, "Застосуйте пресет перед спільним запуском")
            active = list(await db.scalars(select(GroupSearchRun).where(GroupSearchRun.status.in_(ACTIVE))))
            for existing in active:
                if existing.filters.get(AUTOMATIC_PRESET) == preset_id and not existing.filters.get(SEARCH_BOT):
                    return run_data(existing)
            pool = current.get("native_accounts")
            if pool is None:
                pool = ([account] if current.get("verification_accounts") is None and account
                        else verification_accounts(current))
            blocked = {row.account_id for row in active if row.account_id is not None
                       and not row.filters.get(WEB_VERIFICATION)
                       and not (row.filters.get(SEARCH_BOT) and row.filters.get(AUTOMATIC_PRESET) == preset_id)}
            ordered = await rank_parser_accounts(db, pool, active, blocked)
            if not ordered:
                raise HTTPException(409, "Немає вільного доступного акаунта для пошуку за пресетом")
            settings = await asyncio.to_thread(get_settings) if get_settings else {"task_concurrency": 2}
            phrases, skipped, filtered = await native_plan(
                db, preset, expand=continuous, limit=NATIVE_BATCH_SIZE * settings["task_concurrency"] if continuous else None,
            )
            if not phrases:
                return {"status": "waiting", "waiting_reason": "no_new_queries", "skipped_queries": skipped,
                        "filtered_queries": filtered}
            search = SearchOptions.model_validate({**options, "account_id": ordered[0], "queries": phrases})
            selected = ordered[:min(settings["task_concurrency"], len(search.queries))]
            jobs = []
            batch = uuid4().hex
            for index, identifier in enumerate(selected):
                job = await new_run(db, search.model_copy(update={
                    "account_id": identifier, "queries": search.queries[index::len(selected)],
                }))
                job.filters = {**job.filters, AUTOMATIC_PRESET: preset_id, NATIVE_BATCH: batch,
                               NATIVE_CONTINUOUS: continuous}
                if index == 0:
                    job.counters = {**job.counters, "skipped_queries": skipped, "filtered_queries": filtered}
                jobs.append(job)
            await db.commit()
            return run_data(jobs[0])
        else:
            path = web_database()
            current = (await asyncio.to_thread(web_status, path))["options"] if path.exists() else {}
            if current.get("preset_id") == preset_id and current.get("verification_accounts") is not None:
                account = next(iter(current["verification_accounts"]), None)
            await require_idle(db)
        await require_account(db, account)
        phrases, skipped, filtered = await native_plan(db, preset, expand=continuous,
                                                       limit=NATIVE_BATCH_SIZE if continuous else None)
        if not phrases:
            return {"status": "waiting", "waiting_reason": "no_new_queries", "skipped_queries": skipped,
                    "filtered_queries": filtered}
        run = await new_run(db, SearchOptions.model_validate({**options, "account_id": account, "queries": phrases}))
        run.filters = {**run.filters, AUTOMATIC_PRESET: preset_id, NATIVE_BATCH: uuid4().hex,
                       NATIVE_CONTINUOUS: continuous}
        run.counters = {**run.counters, "skipped_queries": skipped, "filtered_queries": filtered}
        await db.commit()
        return run_data(run)

    @router.post("/presets/{preset_id}/verify", status_code=201)
    async def verify_target(preset_id: int, data: TargetVerification, db: DB):
        name = data.username.lower()
        if not USERNAME.fullmatch(name):
            raise HTTPException(422, "Некоректне публічне ім’я")
        await write_transaction(db)
        preset = await lookup(db, GroupSearchPreset, preset_id)
        target = TargetCriteria.model_validate(preset.options.get("target") or {"keywords": preset.options["queries"]})
        filters = preset.options.get("filters", {})
        rows = await asyncio.to_thread(target_rows, CATALOG, web_database(), target, filters)
        match = next((item for item in rows if item.get("username") == name), None)
        category = (match.get("web_finding", {}).get("category") or match.get("audit_category")
                    or assess(match, target, filters)[0]) if match else None
        if category not in {"candidate", "review"} or name in await target_rejections(db):
            raise HTTPException(409, "Запис не очікує перевірки за цим пресетом")
        await require_idle(db)
        path = web_database()
        owner = (await asyncio.to_thread(verification_owners, path)).get(name)
        if owner and path.exists():
            pool = (await asyncio.to_thread(web_status, path))["options"].get("verification_accounts")
            if pool is not None and owner not in pool:
                raise HTTPException(409, "Кандидата закріплено за акаунтом, якого немає у вибраному списку")
        account = owner or data.account_id or preset.options.get("account_id")
        await require_account(db, account)
        run = await new_run(db, SearchOptions(account_id=account, queries=["@" + name], target=target,
                            filters=SearchFilters(kinds=["group", "supergroup"], check_rights=True,
                                                  open_only=False, available_only=False)))
        await db.commit()
        return run_data(run)

    @router.delete("/presets/{preset_id}", status_code=204)
    async def remove_preset(preset_id: int, db: DB):
        await write_transaction(db)
        row = await lookup(db, GroupSearchPreset, preset_id)
        path = web_database()
        if path.exists():
            current = (await asyncio.to_thread(web_status, path))["options"]
            if current.get("preset_id") == preset_id:
                prior = {key: value for key, value in current.items()
                         if key not in {"preset_id", "preset_name", "target", "target_filters"}}
                try:
                    await asyncio.to_thread(configure_web, prior, path, selection=True)
                except ValueError as error:
                    raise HTTPException(409, str(error)) from error
        await db.delete(row)
        await db.commit()

    return router


def target_rows(catalog, web_path, target, filters):
    rows = list(iter_target_catalog(catalog))
    names = {row["username"] for row in rows}
    rows.extend(row for row in candidate_audit(web_path, target, filters) if row.get("username") not in names)
    findings = read_web_findings(web_path, target, filters)
    by_name = {row["username"]: row for row in rows if row.get("username")}
    for name, finding in findings.items():
        item = by_name.get(name)
        if item is None:
            item = {"username": name, "fingerprint": finding["fingerprint"]}
            rows.append(item)
        item["web_finding"] = finding
        if finding["category"] in TARGET_GROUPS:
            # Keep source references and identity, but use the coherent observation for all preset fields.
            item.update(finding["evidence"], checked_at=finding["checked_at"],
                        first_seen_at=finding["first_seen_at"], web_source=finding["source"],
                        web_source_url=finding["source_url"])
    return rows


async def target_rejections(db):
    runs = await db.scalars(select(GroupSearchRun).where(
        func.json_extract(GroupSearchRun.filters, "$.target").is_not(None),
    ).order_by(GroupSearchRun.id))
    rejected = {}
    for run in runs:
        for position, name in enumerate(run.queries):
            result = run.counters.get("candidate_outcomes", {}).get(str(position), {})
            if result.get("outcome") in {"channel", "bot_profile", "unavailable"}:
                rejected[name.removeprefix("@").lower()] = result["reason"]
    return rejected


def utc_value(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def export_names(rows):
    identities, names = set(), set()
    for item in rows:
        name = (item["username"] or "").lower()
        if USERNAME.fullmatch(name) and item["key"] not in identities and name not in names:
            identities.add(item["key"])
            names.add(name)
    return sorted(names)

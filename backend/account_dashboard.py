from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from account_antispam import account_statuses
from automation_control import coordinator_pause_condition
from group_discovery_models import BOT_HISTORY, SEARCH_BOT, GroupSearchPreset, GroupSearchRun
from group_discovery_service import group_search_module
from mailing_models import MailingProfile
from models import (
    CoordinatorControl, CoordinatorRestriction, CoordinatorSchedule, CoordinatorTask, CoordinatorTaskActivity,
    TelegramAccount, TelegramAccountAvailability, TelegramAccountStatusEvent,
)
from parser_models import ParserProfile

MODULES = {
    "native": ("Внутрішній пошук Telegram", "Parser"),
    "bot": ("Search Bot", "Parser"),
    "verification": ("Перевірка груп", "Parser"),
    "parser_read": ("Парсери повідомлень", "Parser"),
    "publication": ("Розсилка по чатах", "Campaigns"),
    "monitoring": ("Моніторинг", "Neuro Commenting"),
    "ai_analysis": ("Аналіз повідомлень", "Neuro Commenting"),
    "sync": ("Синхронізація чатів", "Accounts"),
}
COUNTERS = ("all", "connected", "running", "idle", "pending", "restricted",
            "spam_block", "banned", "authorization", "disconnected", "unknown")
SORTS = Literal["name", "username", "status", "technical", "module", "task_id", "today", "day",
                "pending", "latest", "reason", "retry_at"]


def matches(row, state):
    match state:
        case "all":
            return True
        case "idle":
            return row["ready"]
        case "restricted":
            return bool(row["reason"])
        case "connected" | "disconnected":
            return (row["status"] == "connected") == (state == "connected")
        case "authorization":
            return row["technical"] in ("unauthorized", "session_invalid")
        case "spam_block":
            return row["account_status"] in ("spam_block", "spam_block_until")
        case "banned":
            return row["account_status"] == "banned"
        case _:
            return state in (row["workload"], row["technical"])


def sort_value(row, key):
    value = row[key]
    if key == "pending":
        return value + bool(row["task_id"])
    if key == "task_id":
        return value or 0
    return value if isinstance(value, int) else (value or "").casefold()


def module_for(task_type, flags):
    if task_type != "group_search":
        return task_type
    if flags.get(SEARCH_BOT) or flags.get(BOT_HISTORY):
        return "bot"
    return group_search_module(flags)


def iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


async def account_rows(db, instant, selected_id=None):
    midnight = instant.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Europe/Kyiv")).replace(
        hour=0, minute=0, second=0, microsecond=0,
    ).astimezone(timezone.utc).replace(tzinfo=None)
    tasks = CoordinatorTask
    scope = () if selected_id is None else (tasks.account_id == selected_id,)
    totals = {row.account_id: row for row in (await db.execute(select(
        tasks.account_id,
        func.count().filter(tasks.status == "pending").label("pending"),
        func.count().filter(tasks.status == "completed").label("completed"),
        func.count().filter(tasks.status == "completed", tasks.finished_at >= midnight).label("today"),
        func.count().filter(tasks.status == "completed", tasks.finished_at >= instant - timedelta(days=1)).label("day"),
        func.count().filter(tasks.status == "completed", tasks.finished_at >= instant - timedelta(days=7)).label("week"),
        func.max(func.coalesce(tasks.finished_at, tasks.started_at, tasks.created_at)).label("latest"),
    ).where(*scope).group_by(tasks.account_id))).all()}
    active = {task.account_id: (task, task.module or module_for(task.task_type, flags or {})) for task, flags in (
        await db.execute(select(tasks, GroupSearchRun.filters).outerjoin(
            GroupSearchRun, GroupSearchRun.task_id == tasks.id,
        ).where(tasks.status == "running", *scope).order_by(tasks.id.desc()))
    ).all()}
    restrictions = {row.subject_id: row for row in await db.scalars(select(CoordinatorRestriction).where(
        CoordinatorRestriction.scope == "account", CoordinatorRestriction.recovered_at.is_(None),
    ))}
    pause = await db.scalar(select(CoordinatorControl).where(coordinator_pause_condition()))
    statement = select(TelegramAccount, TelegramAccountAvailability).outerjoin(TelegramAccountAvailability)
    if selected_id is not None:
        statement = statement.where(TelegramAccount.id == selected_id)
    counts = dict.fromkeys(COUNTERS, 0)
    unified = await account_statuses(db, None if selected_id is None else [selected_id], instant)
    output = []
    for account, availability in (await db.execute(statement.order_by(TelegramAccount.id))).all():
        total, restriction = totals.get(account.id), restrictions.get(account.id)
        task, module = active.get(account.id, (None, None))
        connected = account.status == "connected"
        technical = availability.state if availability else "unknown"
        technical = technical if technical in {
            "available", "unauthorized", "session_invalid", "network_error", "unavailable", "spam_block", "banned",
        } else "unknown"
        pending = total.pending if total else 0
        workload = "running" if task else "pending" if pending else "idle"
        ready = (connected and account.enabled and technical in ("unknown", "available")
                 and not restriction and workload == "idle" and not pause)
        counts["all"] += 1
        counts["connected" if connected else "disconnected"] += 1
        if workload != "idle" or ready:
            counts[workload] += 1
        counts["restricted"] += int(bool(restriction))
        status = unified.get(account.id) or {}
        # SpamBlock і блокування беруться з єдиного антиспам-статусу, а не зі стану підключення.
        antispam = status.get("status")
        counts["spam_block"] += int(antispam in ("spam_block", "spam_block_until"))
        counts["banned"] += int(antispam == "banned")
        counts["unknown"] += int(technical == "unknown")
        counts["authorization"] += int(technical in ("unauthorized", "session_invalid"))
        output.append({
            "id": account.id, "name": account.name, "phone": account.phone, "username": account.username,
            "status": account.status, "enabled": account.enabled, "country": account.mailing_country,
            "role": account.role, "created_at": account.created_at.isoformat(),
            "availability_state": availability.state if availability else "unknown",
            "last_success_at": iso(availability.last_success_at) if availability else None,
            "technical": technical, "workload": workload, "module": module, "task_id": task.id if task else None,
            "pending": pending, "today": total.today if total else 0, "day": total.day if total else 0,
            "week": total.week if total else 0, "completed": total.completed if total else 0,
            "latest": iso(total.latest) if total else None, "checked_at": iso(availability.checked_at) if availability else None,
            "reason": restriction.reason if restriction else None, "retry_at": iso(restriction.retry_at) if restriction else None,
            "paused": bool(pause), "ready": ready,
            "account_status": status.get("status", "unchecked"), "status_tone": status.get("tone", "grey"),
            "antispam": status.get("antispam"), "folder_id": status.get("folder_id"),
        })
    return output, counts


async def assignments(db):
    result = []
    for model, module, field in ((MailingProfile, "publication", "account_ids"),
                                (ParserProfile, "parser_read", "account_ids"),
                                (GroupSearchPreset, "native", "account_id")):
        query = select(model.id, model.name, model.options)
        if model is MailingProfile:
            query = query.where(model.archived_at.is_(None))
        for row in (await db.execute(query)).all():
            accounts = row.options.get(field, [])
            if model is GroupSearchPreset and (saved := row.options.get("account_assignments")) is not None:
                for purpose, ids in saved.items():
                    if purpose in ("native", "verification", "bot") and ids is not None:
                        result.append((purpose, row.id, row.name, set(ids)))
                if saved.get("native") is not None:
                    continue
            result.append((module, row.id, row.name, {accounts} if isinstance(accounts, int) else set(accounts or ())))
    for run in await db.scalars(select(GroupSearchRun).where(GroupSearchRun.status.in_(("running", "paused")))):
        if run.account_id and (module := module_for("group_search", run.filters)) in ("bot", "verification"):
            result.append((module, run.id, f"Запуск №{run.id}", {run.account_id}))
    for schedule in await db.scalars(select(CoordinatorSchedule).where(CoordinatorSchedule.account_id.is_not(None))):
        if schedule.task_type in MODULES:
            result.append((schedule.task_type, schedule.id, f"Розклад №{schedule.id}", {schedule.account_id}))
    return result


class AccountName(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    country: str | None = Field(None, max_length=100)


def account_dashboard_router(get_db, monitor=None):
    router = APIRouter(prefix="/api/account-dashboard")
    DB = Annotated[AsyncSession, Depends(get_db)]

    @router.get("")
    async def dashboard(db: DB, q: Annotated[str, Query(max_length=100)] = "", state: str = "all",
                        sort: SORTS = "name", descending: bool = False,
                        offset: Annotated[int, Query(ge=0)] = 0,
                        limit: Annotated[int, Query(ge=1, le=100)] = 25):
        if state not in COUNTERS:
            raise HTTPException(422, "Невідомий стан акаунта")
        rows, counts = await account_rows(db, datetime.now(timezone.utc).replace(tzinfo=None))
        configured = await assignments(db)
        module_key = func.coalesce(CoordinatorTask.module, CoordinatorTask.task_type)
        totals = {row.module: row for row in (await db.execute(select(
            module_key.label("module"),
            func.count().filter(CoordinatorTask.status == "completed").label("completed"),
            func.count().filter(CoordinatorTask.status == "pending").label("pending"),
            func.count(func.distinct(CoordinatorTask.account_id)).filter(CoordinatorTask.status == "pending").label("waiting"),
            func.max(func.coalesce(CoordinatorTask.finished_at, CoordinatorTask.started_at,
                                   CoordinatorTask.created_at)).label("latest"),
        ).group_by(module_key))).all()}
        modules = []
        for module, (title, page) in MODULES.items():
            ids = set().union(*(ids for kind, _, _, ids in configured if kind == module))
            summary = totals.get(module)
            monitor_enabled = module == "monitoring" and monitor is not None and monitor.running
            if monitor_enabled and monitor.account_id:
                ids.add(monitor.account_id)
            modules.append({
                "id": module, "title": title, "page": page, "selected": len(ids),
                "enabled": monitor_enabled,
                "running": sum(row["module"] == module for row in rows),
                "restricted": sum(row["id"] in ids and bool(row["reason"]) for row in rows),
                "waiting": summary.waiting if summary else 0,
                "pending": summary.pending if summary else None, "completed": summary.completed if summary else None,
                "latest": iso(summary.latest) if summary else None,
            })
        term = q.strip().removeprefix("@").casefold()
        filtered = [row for row in rows if matches(row, state) and any(
            term in str(row[key] or "").casefold() for key in ("id", "name", "phone", "username"))]
        filtered.sort(key=lambda row: (sort_value(row, sort), row["id"]), reverse=descending)
        return {"counts": counts, "accounts": filtered[offset:offset + limit], "total": len(filtered), "modules": modules}

    @router.get("/{account_id}")
    async def detail(account_id: int, db: DB, history: Literal["all", "errors"] = "all", offset: int = Query(0, ge=0)):
        rows, _ = await account_rows(db, datetime.now(timezone.utc).replace(tzinfo=None), account_id)
        if not rows:
            raise HTTPException(404, "Акаунт не знайдено")
        query = select(CoordinatorTaskActivity).where(CoordinatorTaskActivity.account_id == account_id)
        if history == "errors":
            query = query.where(CoordinatorTaskActivity.error_category.is_not(None))
        events = await db.scalars(query.order_by(CoordinatorTaskActivity.occurred_at.desc(),
                                                 CoordinatorTaskActivity.task_id.desc()).offset(offset).limit(30))
        changes = await db.scalars(select(TelegramAccountStatusEvent).where(
            TelegramAccountStatusEvent.account_id == account_id,
        ).order_by(TelegramAccountStatusEvent.id.desc()).limit(30))
        tasks = await db.scalars(select(CoordinatorTask).where(
            CoordinatorTask.account_id == account_id, CoordinatorTask.status.in_(("running", "pending")),
        ).order_by(CoordinatorTask.id).limit(50))
        return {
            **rows[0],
            "assignments": [{"module": module, "id": identity, "name": name}
                            for module, identity, name, ids in await assignments(db) if account_id in ids],
            "tasks": [{"id": row.id, "type": row.task_type, "status": row.status,
                       "retry_at": iso(row.available_at)} for row in tasks],
            "history": [{"id": row.task_id, "attempt": row.attempt, "type": row.task_type, "status": row.status,
                         "error": row.error_category, "at": iso(row.occurred_at)} for row in events],
            "status_history": [{"state": row.state, "source": row.source, "at": iso(row.checked_at)} for row in changes],
        }

    @router.patch("/{account_id}")
    async def rename(account_id: int, data: AccountName, db: DB):
        account = await db.get(TelegramAccount, account_id)
        if account is None:
            raise HTTPException(404, "Акаунт не знайдено")
        if not data.name.strip():
            raise HTTPException(422, "Вкажіть назву акаунта")
        name = data.name.strip()
        account.name = name
        if "country" in data.model_fields_set:
            account.mailing_country = (data.country or "").strip() or None
        await db.commit()
        return {"name": name}

    return router

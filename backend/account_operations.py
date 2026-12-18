"""Спільне виконання операторських операцій з акаунтами (профілі, автори повідомлень, праймінг).

- Стан завдань, елементів і журналу зберігається в SQLite: пауза, продовження, зупинка й результати
  переживають оновлення сторінки та перезапуск.
- Одна активна операція з однією сесією: перед кожною дією перевіряються завдання координатора,
  інші операції цього акаунта, аварійна зупинка й чинні обмеження Telegram. Координатор, у свою чергу,
  не бере акаунт із виконуваною операцією (``operation_running``).
- FloodWait зупиняє дію акаунта й записується як обмеження координатора. Операція не переходить на інший акаунт.
- Після аварійного перезапуску незавершені дії не повторюються автоматично: їх спершу треба звірити.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError

from account_operations_models import AccountOperationEvent, AccountOperationItem, AccountOperationJob
from automation_control import account_restricted, emergency_latched
from models import CoordinatorRestriction, CoordinatorTask, TelegramAccount

logger = logging.getLogger(__name__)

PACE = 2.0  # секунд між діями Telegram одного завдання
ACTIVE = ("previewing", "running", "stopping")
FINAL = ("completed", "stopped", "failed")
ITEM_LABELS = {
    "account_missing": "Акаунт не знайдено", "disabled": "Акаунт вимкнено", "disconnected": "Акаунт не підключено",
    "emergency_stop": "Діє аварійна зупинка", "account_restricted": "Діє обмеження Telegram (FloodWait)",
    "account_busy": "Акаунт зайнятий іншим завданням",
}


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def stamp(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def operation_running(account_id_column):
    """Умова для координатора: акаунт зараз виконує операторську операцію."""
    return select(AccountOperationItem.id).where(
        AccountOperationItem.account_id == account_id_column, AccountOperationItem.status == "running",
    ).correlate_except(AccountOperationItem).exists()


async def block_reason(db, account_id, item_id=None):
    """Причина, з якої акаунт зараз не може виконати дію; None — можна."""
    if account_id is None:
        return None
    account = await db.get(TelegramAccount, account_id)
    if account is None:
        return "account_missing"
    if not account.enabled:
        return "disabled"
    if account.status != "connected":
        return "disconnected"
    now = utc_now()
    if await db.scalar(select(emergency_latched())):
        return "emergency_stop"
    if await db.scalar(select(account_restricted(account_id, now))):
        return "account_restricted"
    if await db.scalar(select(CoordinatorTask.id).where(
            CoordinatorTask.account_id == account_id, CoordinatorTask.status == "running").limit(1)):
        return "account_busy"
    other = select(AccountOperationItem.id).where(
        AccountOperationItem.account_id == account_id, AccountOperationItem.status == "running")
    if item_id is not None:
        other = other.where(AccountOperationItem.id != item_id)
    if await db.scalar(other.limit(1)):
        return "account_busy"
    return None


async def record_event(db, job_id, kind, item_id=None, **detail):
    db.add(AccountOperationEvent(job_id=job_id, item_id=item_id, at=utc_now(), kind=kind, detail=detail))


async def record_flood(db, account_id, seconds):
    """FloodWait стає обмеженням координатора: інші модулі теж не використовують акаунт до його завершення."""
    retry_at = utc_now() + timedelta(seconds=max(1, int(seconds or 1)))
    statement = insert(CoordinatorRestriction).values(
        scope="account", subject_id=account_id, operation="", retry_at=retry_at, reason="rate_limit", task_id=None)
    await db.execute(statement.on_conflict_do_update(
        index_elements=["scope", "subject_id", "operation"],
        set_={"retry_at": retry_at, "reason": "rate_limit", "recovered_at": None},
        where=CoordinatorRestriction.retry_at < retry_at,
    ))
    return retry_at


async def create_job(db, module, *, title, payload, items, request_key=None, status="previewing", source_job_id=None):
    """Створює завдання з елементами. Повторний ключ запиту повертає вже створене завдання (без дубля)."""
    if request_key:
        existing = await db.scalar(select(AccountOperationJob).where(AccountOperationJob.request_key == request_key))
        if existing is not None:
            return existing, False
    now = utc_now()
    job = AccountOperationJob(module=module, status=status, title=title[:200], payload=payload, summary={},
                              request_key=request_key, source_job_id=source_job_id, created_at=now, updated_at=now,
                              started_at=now)
    db.add(job)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        existing = await db.scalar(select(AccountOperationJob).where(AccountOperationJob.request_key == request_key))
        return existing, False
    for position, (key, account_id, data) in enumerate(items):
        db.add(AccountOperationItem(job_id=job.id, position=position, key=str(key)[:64], account_id=account_id,
                                    status="pending", data=data, updated_at=now))
    await record_event(db, job.id, "created", items=len(items))
    await db.commit()
    return job, True


def job_view(job, counts=None):
    return {
        "id": job.id, "module": job.module, "status": job.status, "title": job.title, "reason": job.reason,
        "payload": job.payload, "summary": job.summary, "source_job_id": job.source_job_id,
        "counts": counts or {}, "created_at": stamp(job.created_at), "updated_at": stamp(job.updated_at),
        "started_at": stamp(job.started_at), "finished_at": stamp(job.finished_at),
    }


def item_view(item):
    return {"id": item.id, "position": item.position, "key": item.key, "account_id": item.account_id,
            "status": item.status, "reason": item.reason, "reason_label": ITEM_LABELS.get(item.reason),
            "data": item.data, "updated_at": stamp(item.updated_at)}


async def item_counts(db, job_id):
    rows = await db.execute(select(AccountOperationItem.status, AccountOperationItem.id).where(
        AccountOperationItem.job_id == job_id))
    counts = {}
    for status, _ in rows:
        counts[status] = counts.get(status, 0) + 1
    return counts


async def set_item(db, item, status, reason=None, **data):
    item.status, item.reason, item.updated_at = status, reason, utc_now()
    if data:
        item.data = {**(item.data or {}), **data}


class OperationRunner:
    """Фонові виконавці завдань у межах процесу. Стан керування береться з SQLite перед кожною дією."""

    def __init__(self, sessions):
        self.sessions = sessions
        self.tasks: dict[int, asyncio.Task] = {}
        self.handlers = {}

    def register(self, module, handle, finish=None):
        """handle(sessions, job_id, item_id, phase) виконує один елемент і сам записує його стан."""
        self.handlers[module] = (handle, finish)

    def running(self, job_id):
        task = self.tasks.get(job_id)
        return task is not None and not task.done()

    def spawn(self, job_id, module):
        if self.running(job_id):
            return
        self.tasks[job_id] = asyncio.create_task(self.drive(job_id, module))

    async def close(self):
        tasks = [task for task in self.tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def drive(self, job_id, module):
        from telegram_service import DialogSyncError
        handle, finish = self.handlers[module]
        acted = False
        while True:
            async with self.sessions() as db:
                job = await db.get(AccountOperationJob, job_id)
                if job is None:
                    return
                if job.status == "stopping":
                    await db.execute(update(AccountOperationItem).where(
                        AccountOperationItem.job_id == job_id, AccountOperationItem.status == "pending",
                    ).values(status="skipped", reason="stopped", updated_at=utc_now()))
                    job.status, job.finished_at, job.updated_at = "stopped", utc_now(), utc_now()
                    await record_event(db, job_id, "stopped")
                    if finish:
                        await finish(db, job)
                    await db.commit()
                    return
                if job.status not in ("previewing", "running"):
                    return
                phase = job.status
                item = await db.scalar(select(AccountOperationItem).where(
                    AccountOperationItem.job_id == job_id, AccountOperationItem.status == "pending",
                ).order_by(AccountOperationItem.position).limit(1))
                if item is None:
                    job.status = "ready" if phase == "previewing" else "completed"
                    job.updated_at = utc_now()
                    if job.status == "completed":
                        job.finished_at = utc_now()
                    if finish:
                        await finish(db, job)
                    await record_event(db, job_id, "phase_done", phase=phase)
                    await db.commit()
                    return
                reason = await block_reason(db, item.account_id, item.id)
                if reason:
                    await set_item(db, item, "failed" if phase == "running" else "skipped", reason)
                    await record_event(db, job_id, "item_blocked", item.id, reason=reason)
                    await db.commit()
                    continue
                await set_item(db, item, "running", item.reason)
                await db.commit()
                item_id, account_id = item.id, item.account_id
            if acted and PACE:
                await asyncio.sleep(PACE)
            acted = True
            try:
                await handle(self.sessions, job_id, item_id, phase)
            except asyncio.CancelledError:
                raise
            except DialogSyncError as error:
                async with self.sessions() as db:
                    item = await db.get(AccountOperationItem, item_id)
                    job = await db.get(AccountOperationJob, job_id)
                    if error.category == "rate_limit":
                        retry_at = await record_flood(db, account_id, error.retry_after) if account_id else None
                        if item.status == "running":  # стан «потрібне відновлення» не перезаписується
                            await set_item(db, item, "pending" if module == "authors" else "failed", "flood_wait",
                                           retry_at=stamp(retry_at))
                        job.summary = {**(job.summary or {}), "resume_phase": phase}
                        job.status, job.reason, job.updated_at = "paused", "flood_wait", utc_now()
                        await record_event(db, job_id, "flood_wait", item_id, seconds=error.retry_after)
                        await db.commit()
                        return
                    reason = {"unauthorized": "account_unauthorized", "timeout": "timeout"}.get(
                        error.category, "telegram_unavailable")
                    await self._fail_item(db, item, module, reason)
                    await db.commit()
            except Exception:  # noqa: BLE001 — причина зберігається без тексту повідомлень і секретів
                logger.exception("Помилка операції %s, завдання %s", module, job_id)
                async with self.sessions() as db:
                    item = await db.get(AccountOperationItem, item_id)
                    await self._fail_item(db, item, module, "error")
                    await db.commit()

    @staticmethod
    async def _fail_item(db, item, module, reason):
        if item.status == "running":
            status = "restore_required" if module == "priming" and item.data.get("changed") else "failed"
            await set_item(db, item, status, reason)
        await record_event(db, item.job_id, "item_failed", item.id, reason=reason)


async def recover_operations(sessions):
    """Після перезапуску: виконувані завдання стають «Перервано», нічого не повторюється автоматично.

    Профіль, змінений під час збою, потребує повторного перегляду; праймінг — звірки стану таймера;
    читання авторів безпечно продовжити (повідомлення дедуплікуються), але лише за дією оператора.
    """
    from priming_batch import MODULE as PRIMING_BATCH, recover_priming
    async with sessions() as db:
        jobs = list(await db.scalars(select(AccountOperationJob).where(or_(
            AccountOperationJob.status.in_(ACTIVE), and_(AccountOperationJob.module == PRIMING_BATCH,
                                                         AccountOperationJob.status.in_(("queued", "waiting")))))))
        for job in jobs:
            if job.module == PRIMING_BATCH:
                await recover_priming(db, job)
                continue
            running = list(await db.scalars(select(AccountOperationItem).where(
                AccountOperationItem.job_id == job.id, AccountOperationItem.status == "running")))
            for item in running:
                if job.module == "priming":
                    await set_item(db, item, "needs_reconcile", "restart")
                elif job.module in ("profile", "profile_restore") and job.status != "previewing":
                    await set_item(db, item, "needs_preview", "restart")
                else:
                    await set_item(db, item, "pending", "restart")
            if job.status != "stopping":
                job.summary = {**(job.summary or {}), "resume_phase": job.status}
            job.status = "stopped" if job.status == "stopping" else "interrupted"
            job.reason, job.updated_at = "restart", utc_now()
            await record_event(db, job.id, "interrupted", items=len(running))
        await db.commit()
        return len(jobs)


def add_job_routes(router, modules, runner, DB):
    """Спільні маршрути: список, стан, елементи, журнал, пауза, продовження, зупинка."""
    from typing import Annotated

    from fastapi import HTTPException, Query

    async def required_job(db, job_id):
        job = await db.get(AccountOperationJob, job_id)
        if job is None or job.module not in modules:
            raise HTTPException(404, "Завдання не знайдено")
        return job

    async def view(db, job):
        return {**job_view(job, await item_counts(db, job.id)), "active": runner.running(job.id)}

    @router.get("/jobs")
    async def jobs(db: DB, limit: Annotated[int, Query(ge=1, le=100)] = 20):
        rows = await db.scalars(select(AccountOperationJob).where(AccountOperationJob.module.in_(modules))
                                .order_by(AccountOperationJob.id.desc()).limit(limit))
        return [await view(db, job) for job in rows]

    @router.get("/jobs/{job_id}")
    async def job(job_id: int, db: DB):
        return await view(db, await required_job(db, job_id))

    @router.get("/jobs/{job_id}/items")
    async def items(job_id: int, db: DB, offset: Annotated[int, Query(ge=0)] = 0,
                    limit: Annotated[int, Query(ge=1, le=200)] = 100, status: str | None = None):
        await required_job(db, job_id)
        query = select(AccountOperationItem).where(AccountOperationItem.job_id == job_id)
        if status:
            query = query.where(AccountOperationItem.status == status)
        rows = await db.scalars(query.order_by(AccountOperationItem.position).offset(offset).limit(limit))
        return [item_view(item) for item in rows]

    @router.get("/jobs/{job_id}/events")
    async def events(job_id: int, db: DB, offset: Annotated[int, Query(ge=0)] = 0,
                     limit: Annotated[int, Query(ge=1, le=200)] = 100):
        await required_job(db, job_id)
        rows = await db.scalars(select(AccountOperationEvent).where(AccountOperationEvent.job_id == job_id)
                                .order_by(AccountOperationEvent.id.desc()).offset(offset).limit(limit))
        return [{"id": row.id, "item_id": row.item_id, "at": stamp(row.at), "kind": row.kind, "detail": row.detail}
                for row in rows]

    @router.post("/jobs/{job_id}/pause")
    async def pause(job_id: int, db: DB):
        job = await required_job(db, job_id)
        if job.status not in ("previewing", "running"):
            raise HTTPException(409, "Призупинити можна лише виконуване завдання")
        job.summary = {**(job.summary or {}), "resume_phase": job.status}
        job.status, job.reason, job.updated_at = "paused", "operator", utc_now()
        await record_event(db, job.id, "paused")
        await db.commit()
        return await view(db, job)

    @router.post("/jobs/{job_id}/resume")
    async def resume(job_id: int, db: DB):
        job = await required_job(db, job_id)
        if job.status not in ("paused", "interrupted"):
            raise HTTPException(409, "Продовжити можна лише призупинене або перерване завдання")
        if runner.running(job.id):
            raise HTTPException(409, "Завдання ще завершує попередню дію")
        if job.module == "priming":
            raise HTTPException(409, "Праймінг не продовжується: звірте стан таймера і запустіть новий тест")
        job.status = (job.summary or {}).get("resume_phase") or "running"
        job.reason, job.updated_at = None, utc_now()
        await record_event(db, job.id, "resumed")
        await db.commit()
        runner.spawn(job.id, job.module)
        return await view(db, job)

    @router.post("/jobs/{job_id}/stop")
    async def stop(job_id: int, db: DB):
        job = await required_job(db, job_id)
        if job.status in FINAL:
            raise HTTPException(409, "Завдання вже завершено")
        if runner.running(job.id):
            job.status = "stopping"
        else:
            await db.execute(update(AccountOperationItem).where(
                AccountOperationItem.job_id == job.id, AccountOperationItem.status == "pending",
            ).values(status="skipped", reason="stopped", updated_at=utc_now()))
            job.status, job.finished_at = "stopped", utc_now()
            finish = runner.handlers.get(job.module, (None, None))[1]
            if finish:
                await finish(db, job)
        job.updated_at = utc_now()
        await record_event(db, job.id, "stop_requested")
        await db.commit()
        return await view(db, job)

    return required_job, view

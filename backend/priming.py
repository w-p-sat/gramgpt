"""Праймінг: перевірка, чи побачить другий власний акаунт службовий запис про таймер автовидалення
в порожньому особистому діалозі.

- Типово — симуляція без мережі; довільні списки пар працюють лише в симуляції.
- Реальний тест — тільки для двох різних власних підключених акаунтів GramGPT. Сторонні отримувачі не
  підтримуються: без доступу до другої сторони результат отримання неможливо перевірити.
- Відправник з антиспам-обмеженням не бере участі: тест не використовується для обходу обмежень Telegram.
- Тексту не надсилається, історія не очищується, Stories не створюються, загальні налаштування не змінюються.
- Пара з наявною перепискою, невідомим або вже активним таймером пропускається. Порожня доступна історія
  не доводить, що переписки ніколи не було.
- Стан для відновлення (таймер вимкнено) фіксується до першої зміни. Після збою таймер відновлюється, лише
  якщо поточне значення досі тестове. Після перезапуску тест не повторюється, спершу — звірка.
"""
import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from account_antispam import antispam_blocked
from account_operations import (
    AccountOperationItem, AccountOperationJob, add_job_routes, block_reason, create_job, record_event, set_item,
    utc_now,
)
from models import TelegramAccount

TEST_PERIOD = 86400  # таймер на добу
OBSERVE_DELAY, OBSERVE_POLLS = 5.0, 3
STEPS = ("request_accepted", "dialog_visible", "enable_confirmed", "disable_accepted", "disable_confirmed",
         "timer_restored", "push")
STEP_LABELS = {
    "request_accepted": "Запит прийнято", "dialog_visible": "Новий діалог видно",
    "enable_confirmed": "Увімкнення підтверджено", "disable_accepted": "Запит на вимкнення прийнято",
    "disable_confirmed": "Вимкнення підтверджено", "timer_restored": "Таймер відновлено",
    "push": "Push не перевірено",
}
REASONS = {
    "same_account": "Відправник і отримувач — один акаунт", "existing_history": "У діалозі вже є історія",
    "ttl_active": "Таймер уже активний", "ttl_unknown": "Стан таймера невідомий",
    "dialog_exists": "Отримувач уже має діалог з відправником", "recipient_no_username":
    "Отримувач без публічного username — відправник не може знайти його без додавання в контакти",
    "sender_antispam": "Відправник має антиспам-обмеження: тест не виконується", "peer_mismatch":
    "Username отримувача належить іншому користувачу", "peer_not_found": "Отримувача не знайдено",
    "ttl_rejected": "Telegram відхилив зміну таймера", "already_tested": "Для пари вже виконано тест: «з нуля» неможливо",
    "restore_failed": "Таймер не вдалося відновити", "ttl_not_test_value": "Поточний таймер не тестовий — не змінюємо",
    "peer_flood": "Обмеження Telegram (PeerFlood): дії акаунта зупинено",
    "privacy_restricted": "Налаштування приватності отримувача не дозволяють дію",
}
RESTORE_ACTION = ("Відкрийте на акаунті-відправнику особистий діалог з акаунтом-отримувачем → меню → "
                  "«Автовидалення» → «Вимкнено».")


def step(state, **details):
    return {"state": state, "at": utc_now().isoformat(), **details}


class SimulationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pairs: list[tuple[Annotated[str, Field(min_length=1, max_length=64)],
                      Annotated[str, Field(min_length=1, max_length=64)]]] = Field(min_length=1, max_length=200)
    request_key: str | None = Field(None, min_length=8, max_length=64)


class RealInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sender_id: int = Field(gt=0)
    recipient_id: int = Field(gt=0)
    request_key: str | None = Field(None, min_length=8, max_length=64)


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool = False
    acknowledge_service_records: StrictBool = False


def priming_handlers(adapter):
    async def accounts(db, item):
        sender = await db.get(TelegramAccount, item.data["sender_id"])
        recipient = await db.get(TelegramAccount, item.data["recipient_id"])
        return sender.phone, recipient.phone

    async def precheck(sessions, job_id, item_id):
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            sender_phone, recipient_phone = await accounts(db, item)
            blocked = await db.scalar(select(antispam_blocked(item.data["sender_id"])))
            recipient_busy = await block_reason(db, item.data["recipient_id"])
        if blocked or recipient_busy:
            async with sessions() as db:
                item = await db.get(AccountOperationItem, item_id)
                await set_item(db, item, "skipped", "sender_antispam" if blocked else recipient_busy)
                await db.commit()
            return
        sender = await adapter.read_own_profile(sender_phone)
        recipient = await adapter.read_own_profile(recipient_phone)
        state, reason = {"sender_user_id": sender.user_id, "recipient_user_id": recipient.user_id,
                         "recipient_username": recipient.username}, None
        if sender.user_id == recipient.user_id:
            reason = "same_account"
        elif not recipient.username:
            reason = "recipient_no_username"
        else:
            try:
                state["sender_side"] = await adapter.read_sender_state(sender_phone, recipient.username,
                                                                       recipient.user_id)
            except adapter.PeerUnavailable as error:
                reason = error.reason
            if reason is None:
                state["recipient_side"] = await adapter.observe_pair(recipient_phone, sender.user_id)
                reason = skip_reason(state)
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            await set_item(db, item, "skipped" if reason else "ready", reason, precheck=state)
            await db.commit()

    async def restore(phone, item_data):
        pre = item_data["precheck"]
        return await restore_timer(adapter, phone, pre["recipient_username"], pre["recipient_user_id"])

    async def save(sessions, item_id, status=None, reason=None, **data):
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            await set_item(db, item, status or item.status, reason if status else item.reason, **data)
            await db.commit()
            return dict(item.data)

    async def run(sessions, job_id, item_id):
        async with sessions() as db:
            item = await db.get(AccountOperationItem, item_id)
            sender_phone, recipient_phone = await accounts(db, item)
            data = dict(item.data)
            blocked = await db.scalar(select(antispam_blocked(data["sender_id"])))
            recipient_busy = await block_reason(db, data["recipient_id"])
        pre = data["precheck"]
        if blocked or recipient_busy:
            await save(sessions, item_id, "skipped", "sender_antispam" if blocked else recipient_busy)
            return
        # Повторна перевірка безпосередньо перед зміною: стан міг змінитися після перегляду.
        sender_side = await adapter.read_sender_state(sender_phone, pre["recipient_username"], pre["recipient_user_id"])
        before = await adapter.observe_pair(recipient_phone, pre["sender_user_id"])
        reason = skip_reason({**pre, "sender_side": sender_side, "recipient_side": before})
        if reason:
            await save(sessions, item_id, "skipped", reason, recheck={"sender_side": sender_side,
                                                                     "recipient_side": before})
            return

        async def store(status=None, reason=None, **values):
            await save(sessions, item_id, status, reason, **values)

        async def note(kind, **detail):
            async with sessions() as db:
                await record_event(db, job_id, kind, item_id, **detail)
                await db.commit()

        await timer_test(adapter, sender_phone, recipient_phone, {**pre, "before": before}, store, note)

    async def simulate(sessions, job_id, item_id):
        steps = {key: step("simulated") for key in STEPS if key != "push"}
        steps["push"] = step("not_checked")
        await save(sessions, item_id, "done", None, steps=steps, simulation=True)

    async def handle(sessions, job_id, item_id, phase):
        async with sessions() as db:
            job = await db.get(AccountOperationJob, job_id)
            mode = job.payload.get("mode")
        if mode == "simulation":
            await simulate(sessions, job_id, item_id)
        elif phase == "previewing":
            await precheck(sessions, job_id, item_id)
        else:
            await run(sessions, job_id, item_id)

    return handle, restore


async def restore_timer(adapter, phone, username, user_id):
    """Повертає таймер у вимкнений стан, лише якщо поточне значення досі тестове."""
    current = await adapter.read_sender_state(phone, username, user_id)
    if current["ttl"] == 0:
        return "restored"
    if current["ttl"] != TEST_PERIOD:
        return "ttl_not_test_value"
    await adapter.set_pair_ttl(phone, username, user_id, 0)
    current = await adapter.read_sender_state(phone, username, user_id)
    return "restored" if current["ttl"] == 0 else "restore_failed"


async def observe_events(adapter, phone, sender_id, period, min_id, sleep):
    for poll in range(OBSERVE_POLLS):
        await sleep(OBSERVE_DELAY)
        seen = await adapter.observe_pair(phone, sender_id, min_id=min_id)
        event = next((row for row in seen["events"] if row["period"] == period and row["id"] > min_id), None)
        if event or poll == OBSERVE_POLLS - 1:
            return seen, event
    return None, None


async def timer_test(adapter, sender_phone, recipient_phone, pre, save, note, sleep=None):
    """Один тест таймера автовидалення в особистому діалозі відправника з підтвердженим отримувачем.

    pre: recipient_username, recipient_user_id, sender_user_id і before — стан отримувача до зміни (або None).
    Без сесії отримувача (recipient_phone None) події з його боку не спостерігаються: «не перевірено».
    Тексту не надсилає. Після ввімкнення таймер вимикається; після збою відновлюється, лише якщо досі тестовий.
    """
    sleep = sleep or asyncio.sleep
    username, user_id = pre["recipient_username"], pre["recipient_user_id"]
    before = pre.get("before")
    steps = {"push": step("not_checked")}
    await save(restore_state={"ttl": 0}, changed=False, steps=steps, before=before)
    try:
        accepted = await adapter.set_pair_ttl(sender_phone, username, user_id, TEST_PERIOD)
    except adapter.PeerUnavailable as error:
        await save("failed", error.reason, steps=steps)
        return
    steps["request_accepted"] = step("yes", message_id=accepted.get("message_id"))
    await save(changed=True, steps=steps)
    await note("ttl_enabled_request", period=TEST_PERIOD)
    try:
        event = None
        if recipient_phone:
            seen, event = await observe_events(adapter, recipient_phone, pre["sender_user_id"], TEST_PERIOD, 0, sleep)
            steps["dialog_visible"] = step("yes" if seen and seen["present"] else "no",
                                           dialog_count_before=(before or {}).get("dialog_count"),
                                           dialog_count_after=seen["dialog_count"] if seen else None)
            steps["enable_confirmed"] = step("yes", message_id=event["id"], event_at=event["at"],
                                             period=event["period"]) if event else step("no")
        else:
            steps["dialog_visible"] = step("not_checked")
            steps["enable_confirmed"] = step("not_checked")
        await save(steps=steps)
        disabled = await adapter.set_pair_ttl(sender_phone, username, user_id, 0)
        steps["disable_accepted"] = step("yes", message_id=disabled.get("message_id"))
        await note("ttl_disabled_request", period=0)
        if recipient_phone:
            _, off = await observe_events(adapter, recipient_phone, pre["sender_user_id"], 0,
                                          event["id"] if event else 0, sleep)
            steps["disable_confirmed"] = step("yes", message_id=off["id"], event_at=off["at"], period=0) if off \
                else step("no")
        else:
            steps["disable_confirmed"] = step("not_checked")
        final = await adapter.read_sender_state(sender_phone, username, user_id)
        restored = final["ttl"] == 0
        steps["timer_restored"] = step("yes" if restored else "no", ttl=final["ttl"])
        await save("done" if restored else "restore_required", None if restored else "restore_failed",
                   steps=steps, changed=not restored, action=None if restored else RESTORE_ACTION)
    except Exception:
        # Збій після ввімкнення: відновлюємо, лише якщо таймер досі тестовий.
        outcome = "restore_failed"
        try:
            outcome = await restore_timer(adapter, sender_phone, username, user_id)
        except Exception:  # noqa: BLE001
            pass
        steps["timer_restored"] = step("yes" if outcome == "restored" else "no")
        await save("failed" if outcome == "restored" else "restore_required",
                   "error" if outcome == "restored" else outcome, steps=steps,
                   changed=outcome != "restored", action=None if outcome == "restored" else RESTORE_ACTION)
        raise


def skip_reason(state):
    sender_side, recipient_side = state.get("sender_side") or {}, state.get("recipient_side") or {}
    if not sender_side.get("ttl_known", True):
        return "ttl_unknown"
    if sender_side.get("ttl"):
        return "ttl_active"
    if sender_side.get("has_history"):
        return "existing_history"
    if recipient_side.get("present"):
        return "dialog_exists"
    return None


def priming_router(get_db, runner, adapter=None):
    if adapter is None:
        import telegram_account_ops as adapter
    router = APIRouter(prefix="/api/priming")
    DB = Annotated[AsyncSession, Depends(get_db)]
    handle, restore = priming_handlers(adapter)
    runner.register("priming", handle)
    required_job, view = add_job_routes(router, ("priming",), runner, DB)

    @router.get("/info")
    async def info():
        return {"test_period": TEST_PERIOD, "steps": STEP_LABELS, "reasons": REASONS, "restore_action": RESTORE_ACTION,
                "ttl_supported": adapter.ttl_supported()}

    @router.post("/simulations", status_code=201)
    async def simulation(data: SimulationInput, db: DB):
        """Локальна симуляція без мережі: результат ніколи не позначається як перевірка Telegram."""
        job, created = await create_job(
            db, "priming", title=f"Симуляція праймінгу: {len(data.pairs)} пар", status="running",
            payload={"mode": "simulation"}, request_key=data.request_key,
            items=[(f"{index}", None, {"sender": sender, "recipient": recipient})
                   for index, (sender, recipient) in enumerate(data.pairs)])
        if created:
            runner.spawn(job.id, "priming")
        return await view(db, job)

    @router.post("/tests", status_code=201)
    async def create_test(data: RealInput, db: DB):
        """Перевірка пари власних акаунтів (лише читання). Зміни таймера — окремою дією «Запустити тест»."""
        if not adapter.ttl_supported():
            raise HTTPException(409, "Поточна версія клієнта Telegram не підтримує зміну таймера")
        if data.sender_id == data.recipient_id:
            raise HTTPException(422, REASONS["same_account"])
        accounts = {row.id: row for row in await db.scalars(select(TelegramAccount).where(
            TelegramAccount.id.in_((data.sender_id, data.recipient_id))))}
        if len(accounts) != 2:
            raise HTTPException(422, "Обидва акаунти мають бути власними акаунтами GramGPT")
        for account in accounts.values():
            if not account.enabled or account.status != "connected":
                raise HTTPException(422, f"Акаунт «{account.name}» вимкнений або не підключений")
        if await db.scalar(select(antispam_blocked(data.sender_id))):
            raise HTTPException(409, REASONS["sender_antispam"])
        key = f"{data.sender_id}:{data.recipient_id}"
        previous = await db.scalar(select(AccountOperationItem.id).join(AccountOperationJob).where(
            AccountOperationJob.module == "priming", AccountOperationItem.key == key,
            AccountOperationItem.status.in_(("done", "restore_required", "needs_reconcile", "failed"))).limit(1))
        if previous:
            raise HTTPException(409, REASONS["already_tested"])
        if await db.scalar(select(AccountOperationItem.id).join(AccountOperationJob).where(
                AccountOperationJob.module == "priming", AccountOperationItem.key == key,
                AccountOperationJob.status.in_(("previewing", "ready", "running", "paused"))).limit(1)):
            raise HTTPException(409, "Для цієї пари вже є незавершений тест")
        names = f"{accounts[data.sender_id].name} → {accounts[data.recipient_id].name}"
        job, created = await create_job(
            db, "priming", title=f"Праймінг: {names}", payload={"mode": "real"}, request_key=data.request_key,
            items=[(key, data.sender_id, {"sender_id": data.sender_id, "recipient_id": data.recipient_id,
                                          "names": names})])
        if created:
            runner.spawn(job.id, "priming")
        return await view(db, job)

    @router.post("/tests/{job_id}/run")
    async def run(job_id: int, data: RunInput, db: DB):
        job = await required_job(db, job_id)
        if job.payload.get("mode") != "real":
            raise HTTPException(409, "Симуляція не запускає реальних дій")
        if job.status in ("running", "completed") and job.payload.get("started"):
            return await view(db, job)  # подвійний клік не запускає тест удруге
        if not (data.confirm and data.acknowledge_service_records):
            raise HTTPException(422, "Підтвердьте запуск і попередження про службові записи")
        if job.status != "ready":
            raise HTTPException(409, "Спершу дочекайтеся перевірки пари")
        ready = list(await db.scalars(select(AccountOperationItem).where(
            AccountOperationItem.job_id == job.id, AccountOperationItem.status == "ready")))
        if not ready:
            raise HTTPException(409, "Пару пропущено під час перевірки — тест неможливий")
        for item in ready:
            item.status, item.updated_at = "pending", utc_now()
        job.payload = {**job.payload, "started": True}
        job.status, job.updated_at = "running", utc_now()
        await record_event(db, job.id, "run_confirmed")
        await db.commit()
        runner.spawn(job.id, "priming")
        return await view(db, job)

    @router.post("/tests/{job_id}/reconcile")
    async def reconcile(job_id: int, db: DB):
        """Звірка після збою чи перезапуску: таймер відновлюється, лише якщо досі тестовий. Тест не повторюється."""
        job = await required_job(db, job_id)
        if runner.running(job.id):
            raise HTTPException(409, "Тест ще виконується")
        items = list(await db.scalars(select(AccountOperationItem).where(
            AccountOperationItem.job_id == job.id,
            AccountOperationItem.status.in_(("needs_reconcile", "restore_required")))))
        if not items:
            raise HTTPException(409, "Звірка не потрібна")
        results = []
        for item in items:
            if not (item.data.get("precheck") or {}).get("recipient_username"):
                await set_item(db, item, "failed", "nothing_changed", changed=False)
                continue
            if reason := await block_reason(db, item.account_id):
                results.append({"item_id": item.id, "result": reason})
                continue
            sender = await db.get(TelegramAccount, item.data["sender_id"])
            data = dict(item.data)
            outcome = await restore(sender.phone, data)
            steps = {**data.get("steps", {}), "timer_restored": step("yes" if outcome == "restored" else "no")}
            if outcome == "restored":
                await set_item(db, item, "done" if item.status == "restore_required" else "failed",
                               "reconciled", steps=steps, changed=False, action=None)
            else:
                await set_item(db, item, "restore_required", outcome, steps=steps, action=RESTORE_ACTION)
            await record_event(db, job.id, "reconciled", item.id, result=outcome)
            results.append({"item_id": item.id, "result": outcome})
        await db.commit()
        return {"results": results, "job": await view(db, job)}

    @router.get("/accounts")
    async def accounts(db: DB):
        """Власні акаунти для вибору пари; стан антиспаму відправника показується окремо."""
        rows = await db.scalars(select(TelegramAccount).order_by(TelegramAccount.id))
        result = []
        for account in rows:
            result.append({"id": account.id, "name": account.name, "username": account.username,
                           "connected": account.status == "connected", "enabled": account.enabled,
                           "antispam_blocked": bool(await db.scalar(select(antispam_blocked(account.id))))})
        return result

    return router

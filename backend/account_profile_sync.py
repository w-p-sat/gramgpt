"""Синхронізація метаданих профілю підключених акаунтів (публічний username) через їхні власні сесії.

Чому username був порожнім: раніше він записувався лише під час ручної перевірки доступності акаунта, а
username із get_me() під час входу відкидався. Імпортовані сесії й акаунти, підключені до цього виправлення,
лишалися з username = NULL.

Синхронізація лише читає власний профіль кожного підключеного акаунта (users.getFullUser для себе) — по одному
акаунту, з паузою між зверненнями. Акаунти з обмеженням координатора пропускаються, FloodWait зупиняє проходження
й стає обмеженням координатора. Акаунт без публічного username лишається видимим: поле просто порожнє.
Заодно власні акаунти з username стають підтвердженими отримувачами праймінгу (Telegram ID із сесії).
"""
import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import select

from account_operations import record_flood, stamp, utc_now
from automation_control import account_restricted
from models import TelegramAccount
from priming_batch import remember_recipient
from telegram_service import DialogSyncError

logger = logging.getLogger(__name__)
TIMEOUT = 20
PAUSE = 1.0  # секунд між зверненнями різних акаунтів


class SyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_ids: Annotated[list[StrictInt] | None, Field(max_length=500)] = None


class ProfileSync:
    def __init__(self, sessions, adapter, pause=None):
        self.sessions, self.adapter, self.pause = sessions, adapter, pause
        self.task = None
        self.state = self.empty()

    @staticmethod
    def empty():
        return {"running": False, "total": 0, "done": 0, "updated": 0, "with_username": 0, "without_username": 0,
                "failed": 0, "skipped": 0, "stopped": None, "started_at": None, "finished_at": None}

    def view(self):
        return dict(self.state)

    def start(self, account_ids=None):
        if self.task is not None and not self.task.done():
            raise HTTPException(409, "Синхронізація профілів уже виконується")
        self.state = {**self.empty(), "running": True, "started_at": stamp(utc_now())}
        self.task = asyncio.create_task(self.run(account_ids))
        return self.view()

    async def run(self, account_ids=None):
        state = self.state
        try:
            async with self.sessions() as db:
                query = select(TelegramAccount.id, TelegramAccount.phone).where(
                    TelegramAccount.enabled.is_(True), TelegramAccount.status == "connected")
                if account_ids is not None:
                    query = query.where(TelegramAccount.id.in_(account_ids))
                rows = (await db.execute(query.order_by(TelegramAccount.id))).all()
            state["total"] = len(rows)
            for position, (account_id, phone) in enumerate(rows):
                pause = PAUSE if self.pause is None else self.pause
                if position and pause:
                    await asyncio.sleep(pause)
                async with self.sessions() as db:
                    restricted = await db.scalar(select(account_restricted(account_id, utc_now())))
                if restricted:
                    state["skipped"] += 1
                    state["done"] += 1
                    continue
                try:
                    async with asyncio.timeout(TIMEOUT):
                        profile = await self.adapter.read_own_profile(phone)
                except DialogSyncError as error:
                    if error.category == "rate_limit":
                        async with self.sessions() as db:
                            await record_flood(db, account_id, error.retry_after)
                            await db.commit()
                        state["failed"] += 1
                        state["stopped"] = "rate_limit"
                        break
                    state["failed"] += 1
                    state["done"] += 1
                    continue
                except Exception:  # noqa: BLE001 — сесія недоступна: акаунт лишається без змін
                    state["failed"] += 1
                    state["done"] += 1
                    continue
                async with self.sessions() as db:
                    account = await db.get(TelegramAccount, account_id)
                    if account is not None and account.phone == phone:
                        if account.username != profile.username:
                            account.username = profile.username
                            state["updated"] += 1
                        if profile.username:
                            await remember_recipient(db, profile.user_id, profile.username, "account", account.name,
                                                     account.id, reactivate=False)
                        await db.commit()
                state["with_username" if profile.username else "without_username"] += 1
                state["done"] += 1
        except Exception:  # noqa: BLE001
            logger.exception("Синхронізація профілів акаунтів перервана")
            state["stopped"] = "error"
        finally:
            state["running"] = False
            state["finished_at"] = stamp(utc_now())


def profile_sync_router(sessions, adapter=None, pause=None):
    if adapter is None:
        import telegram_account_ops as adapter
    router = APIRouter(prefix="/api/accounts/profiles")
    sync = ProfileSync(sessions, adapter, pause)
    router.sync = sync

    @router.get("/sync")
    async def sync_state():
        return sync.view()

    @router.post("/sync", status_code=202)
    async def start_sync(data: SyncInput | None = None):
        """Оновити username підключених акаунтів з Telegram (лише читання власного профілю)."""
        return sync.start(data.account_ids if data else None)

    return router

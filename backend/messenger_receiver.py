"""Отримання нових повідомлень у реальному часі для модуля «Повідомлення».

- Для кожного підключеного акаунта тримається одне постійне з'єднання на копії ключа авторизації його наявної
  сесії (адаптер ``listen``). Файл сесії не тримається відкритим і нова авторизація не створюється, тож інші
  модулі працюють з тією самою сесією як і раніше.
- Після кожного (пере)підключення виконується звірка акаунта (``sync_account``): так у базу потрапляють
  повідомлення, що прийшли, поки з'єднання не було, зокрема під час першого запуску. Події, що надходять під час
  звірки, чекають на її завершення, тож в історії не лишається пропусків.
- Події (нове вхідне чи вихідне повідомлення, зокрема надіслане з іншого пристрою, редагування, прочитання)
  записуються в базу одразу, а інтерфейс бачить їх через revision.
- Втрата з'єднання: повторні спроби з наростальною паузою (до 5 хв). FloodWait стає обмеженням координатора, і
  акаунт чекає до його завершення. Недійсна сесія не перевіряється частіше ніж раз на 10 хв.
- Вимкнення «Автоматичного отримання» в налаштуваннях або аварійна зупинка GramGPT закривають усі з'єднання.
"""
import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select

from account_operations import record_flood
from automation_control import account_restricted, emergency_latched
from messenger_models import MessengerDialog
from messenger_sync import DEFAULT_SYNC, apply_top, read_setting, store_messages, utc_now
from models import TelegramAccount
from telegram_service import DialogSyncError

logger = logging.getLogger(__name__)
STAGGER = 2.0           # пауза між першими підключеннями акаунтів
FIRST_RETRY = 5
MAX_RETRY = 300
UNAUTHORIZED_RETRY = 600
RESTRICTED_CHECK = 60
STABLE = 60             # після стількох секунд на зв'язку пауза повторних спроб скидається
USER_FIELDS = ("title", "first_name", "last_name", "username", "phone", "is_bot", "peer_status")


class MessengerReceiver:
    def __init__(self, sessions, sync, stagger=None, period=15.0):
        self.sessions, self.sync = sessions, sync
        self.stagger = STAGGER if stagger is None else stagger
        self.period = period
        self.tasks = {}
        self.status = {}
        self.ready = {}
        self.worker = None
        self.enabled = False
        self.catch_up_tasks = set()
        self.db_tasks = set()

    async def finish(self, coro):
        """Робота з базою доводиться до кінця навіть під час зупинки: скасування посеред запиту лишає відкрите з'єднання."""
        task = asyncio.create_task(coro)
        self.db_tasks.add(task)
        task.add_done_callback(self.db_tasks.discard)
        return await asyncio.shield(task)

    async def is_restricted(self, account_id):
        async with self.sessions() as db:
            return await db.scalar(select(account_restricted(account_id, utc_now())))

    async def save_flood(self, account_id, seconds):
        async with self.sessions() as db:
            retry_at = await record_flood(db, account_id, seconds)
            await db.commit()
            return retry_at

    @property
    def adapter(self):
        return self.sync.adapter

    # ---------------- стан для інтерфейсу

    def set_status(self, account_id, state, error=None, retry_at=None):
        previous = self.status.get(account_id, {})
        changed = previous.get("state") != state or previous.get("error") != error
        self.status[account_id] = {"state": state, "error": error, "retry_at": retry_at,
                                   "since": utc_now() if changed else previous.get("since")}
        if changed:
            self.sync.bump()

    def summary(self):
        online = sum(1 for row in self.status.values() if row["state"] == "online")
        return {"enabled": self.enabled, "online": online, "total": len(self.tasks)}

    # ---------------- керування з'єднаннями

    async def reconcile(self):
        """Запускає з'єднання для підключених акаунтів і закриває зайві."""
        self.enabled, wanted = await self.finish(self.wanted())
        for account_id in [key for key in self.tasks if key not in wanted]:
            await self.stop_account(account_id)
        position = 0
        for account_id, phone in wanted.items():
            task = self.tasks.get(account_id)
            if task is None or task.done():
                self.tasks[account_id] = asyncio.create_task(self.run_account(account_id, phone, position * self.stagger))
                position += 1

    async def wanted(self):
        async with self.sessions() as db:
            settings = await read_setting(db, "sync", DEFAULT_SYNC)
            latched = await db.scalar(select(emergency_latched()))
            enabled = bool(settings["auto"]) and not latched
            if not enabled:
                return False, {}
            return True, {account.id: account.phone for account in await db.scalars(
                select(TelegramAccount).where(TelegramAccount.enabled.is_(True), TelegramAccount.status == "connected")
                .order_by(TelegramAccount.id))}

    async def stop_account(self, account_id):
        task = self.tasks.pop(account_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.status.pop(account_id, None)
        self.ready.pop(account_id, None)
        self.sync.bump()

    async def run_account(self, account_id, phone, delay):
        if delay:
            await asyncio.sleep(delay)
        backoff = FIRST_RETRY
        while True:
            if await self.finish(self.is_restricted(account_id)):
                self.set_status(account_id, "restricted", "account_restricted")
                await asyncio.sleep(RESTRICTED_CHECK)
                continue
            self.set_status(account_id, "connecting")
            gate = self.ready[account_id] = asyncio.Event()
            started = None

            async def on_ready():
                nonlocal started
                started = utc_now()
                self.set_status(account_id, "online")
                # Звірка після підключення: усе, що прийшло без з'єднання. Події чекають на її завершення.
                try:
                    await self.finish(self.sync.sync_account(account_id))
                except Exception:  # noqa: BLE001
                    logger.exception("Звірка повідомлень після підключення")
                finally:
                    gate.set()

            async def on_event(event):
                await gate.wait()
                try:
                    await self.finish(self.handle(account_id, event))
                except Exception:  # noqa: BLE001
                    logger.exception("Обробка нового повідомлення")

            wait = backoff
            try:
                await self.adapter.listen(phone, on_event, on_ready)
                self.set_status(account_id, "retrying", "network", utc_now() + timedelta(seconds=wait))
            except asyncio.CancelledError:
                raise
            except DialogSyncError as error:
                if error.category == "rate_limit":
                    retry_at = await self.finish(self.save_flood(account_id, error.retry_after))
                    self.set_status(account_id, "restricted", "rate_limit", retry_at)
                    wait = max(1, error.retry_after or 1)
                elif error.category == "unauthorized":
                    wait = UNAUTHORIZED_RETRY
                    self.set_status(account_id, "unauthorized", "unauthorized", utc_now() + timedelta(seconds=wait))
                else:
                    self.set_status(account_id, "retrying", error.category, utc_now() + timedelta(seconds=wait))
            except (ConnectionError, OSError, TimeoutError):
                self.set_status(account_id, "retrying", "network", utc_now() + timedelta(seconds=wait))
            except Exception:  # noqa: BLE001
                logger.exception("З'єднання для отримання повідомлень")
                self.set_status(account_id, "retrying", "telegram_error", utc_now() + timedelta(seconds=wait))
            finally:
                gate.set()
            stable = started is not None and (utc_now() - started).total_seconds() >= STABLE
            backoff = FIRST_RETRY if stable else min(MAX_RETRY, backoff * 2)
            await asyncio.sleep(wait)

    # ---------------- події

    async def handle(self, account_id, event):
        """Записує подію в базу. Новий співрозмовник отримує повні дані наступною звіркою акаунта."""
        peer_id, kind = event["peer_id"], event["type"]
        new_dialog = False
        async with self.sync.write_lock(account_id):
            async with self.sessions() as db:
                dialog = await db.scalar(select(MessengerDialog).where(
                    MessengerDialog.account_id == account_id, MessengerDialog.peer_id == peer_id))
                if kind in ("message", "edit"):
                    user = event.get("user")
                    if dialog is None:
                        new_dialog = True
                        dialog = MessengerDialog(account_id=account_id, peer_id=peer_id, last_message_id=0,
                                                 title=(user or {}).get("title") or str(peer_id))
                        db.add(dialog)
                        await db.flush()
                    if user:
                        for key in USER_FIELDS:
                            setattr(dialog, key, user[key])
                    row = event["message"]
                    added = await store_messages(db, dialog, [row])
                    apply_top(dialog, row)
                    # Уже прочитане (межа прочитання вища) не стає непрочитаним повторно.
                    if kind == "message" and added and not row["out"] and row["telegram_id"] > (dialog.read_inbox_max_id or 0):
                        dialog.unread_count = (dialog.unread_count or 0) + 1
                        dialog.archived = dialog.archived and dialog.muted  # Telegram повертає з архіву, якщо не вимкнено
                elif dialog is None:
                    return
                elif kind == "read_inbox":
                    # Прочитано в Telegram (телефон, Telegram Desktop). Застаріла подія не повертає «непрочитано».
                    if event["max_id"] < (dialog.read_inbox_max_id or 0):
                        return
                    dialog.read_inbox_max_id = event["max_id"]
                    dialog.unread_count = event["still_unread"]
                    dialog.unread_mark = False
                elif kind == "read_outbox":
                    dialog.read_outbox_max_id = max(dialog.read_outbox_max_id or 0, event["max_id"])
                elif kind == "unread_mark":
                    dialog.unread_mark = event["value"]
                else:
                    return
                await db.commit()
        self.sync.bump()
        if new_dialog:
            self.catch_up(account_id)

    def catch_up(self, account_id):
        task = asyncio.create_task(self.finish(self.sync.sync_account(account_id)))
        self.catch_up_tasks.add(task)
        task.add_done_callback(self.catch_up_tasks.discard)

    # ---------------- фоновий цикл

    async def loop(self):
        while True:
            try:
                await self.reconcile()
            except Exception:  # noqa: BLE001
                logger.exception("Керування з'єднаннями отримання повідомлень")
            await asyncio.sleep(self.period)

    def start(self):
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self.loop())

    async def stop(self):
        tasks = [self.worker, *self.tasks.values(), *self.catch_up_tasks]
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*[task for task in tasks if task is not None], return_exceptions=True)
        await asyncio.gather(*self.db_tasks, return_exceptions=True)
        self.worker = None
        self.tasks.clear()
        self.status.clear()
        self.ready.clear()

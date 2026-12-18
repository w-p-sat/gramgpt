"""Синхронізація особистих діалогів підключених акаунтів у локальну базу модуля «Повідомлення».

- Один прохід акаунта = один короткий сеанс читання діалогів (основний список і архів) плюс сторінки нових
  повідомлень для діалогів, де змінилося верхнє повідомлення. Таких сторінок не більше HISTORY_PER_PASS за
  прохід, решта діалогів оновиться наступним проходом. Акаунти обробляються по черзі з паузою PAUSE.
- Автоматичне отримання типово ввімкнене (на прохання користувача): нові повідомлення надходять через постійні
  з'єднання (messenger_receiver), а повна звірка всіх акаунтів виконується раз на interval секунд. Ручне
  «Оновити» працює завжди.
- Записи в базу для одного акаунта (звірка, приймач, надсилання) серіалізуються write_lock, тож одне повідомлення
  не записується двічі одночасно.
- Аварійна зупинка GramGPT зупиняє автоматичний режим.
- FloodWait стає обмеженням координатора (record_flood): акаунт не використовується до завершення паузи, і цю
  паузу бачать усі модулі.
- Акаунти з чинним обмеженням пропускаються.
- Дублікати неможливі: повідомлення унікальні за (діалог, Telegram ID), а нове лише оновлює наявний рядок.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select

from account_operations import record_flood
from automation_control import account_restricted, emergency_latched
from messenger_models import MessengerAccountState, MessengerDialog, MessengerMessage, MessengerSetting
from models import TelegramAccount
from telegram_service import DialogSyncError

logger = logging.getLogger(__name__)
PAUSE = 1.0
HISTORY_PER_PASS = 20
FIRST_PAGE = 30
NEW_PAGE = 100
OLDER_PAGE = 50
TIMEOUT = 90
DEFAULT_SYNC = {"auto": True, "interval": 600}
MIN_INTERVAL = 30
PENDING_BASE = 10 ** 12

MEDIA_LABELS = {"photo": "Фото", "video": "Відео", "voice": "Голосове повідомлення", "round": "Відеоповідомлення",
                "document": "Документ", "audio": "Аудіо", "sticker": "Стікер", "link": "Посилання",
                "service": "Службова подія", "other": "Вкладення"}


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def preview(row):
    text = (row.get("text") or "").strip().replace("\n", " ")
    kind = row.get("media_kind")
    if kind == "sticker":
        emoji = (row.get("media") or {}).get("emoji")
        return f"{emoji} Стікер" if emoji else "Стікер"
    if kind and kind != "link" and not text:
        name = (row.get("media") or {}).get("name")
        return f"{MEDIA_LABELS.get(kind, 'Вкладення')}{': ' + name if name and kind == 'document' else ''}"
    if kind in ("photo", "video", "document", "voice", "audio") and text:
        return f"{MEDIA_LABELS[kind]} · {text}"[:300]
    return text[:300]


async def read_setting(db, key, default):
    row = await db.get(MessengerSetting, key)
    return {**default, **(row.value if row else {})}


async def store_messages(db, dialog, rows):
    """Вставляє або оновлює повідомлення за Telegram ID. Повертає кількість нових."""
    if not rows:
        return 0
    ids = [row["telegram_id"] for row in rows]
    existing = {message.telegram_id: message for message in await db.scalars(select(MessengerMessage).where(
        MessengerMessage.dialog_id == dialog.id, MessengerMessage.telegram_id.in_(ids)))}
    added = 0
    for row in rows:
        message = existing.get(row["telegram_id"])
        if message is None:
            message = MessengerMessage(dialog_id=dialog.id, telegram_id=row["telegram_id"], state="sent")
            db.add(message)
            existing[row["telegram_id"]] = message
            added += 1
        for key in ("date", "edit_date", "out", "text", "reply_to_id", "forward_from", "media_kind", "media", "links",
                    "reactions"):
            setattr(message, key, row.get(key))
        message.sort_key = row["telegram_id"]
    return added


def apply_top(dialog, top):
    if top is None:
        return
    if top["telegram_id"] >= dialog.last_message_id:
        dialog.last_message_id = top["telegram_id"]
        dialog.last_message_at = top["date"]
        dialog.last_preview = preview(top)
        dialog.last_out = top["out"]
        dialog.last_media = top.get("media_kind")


async def unread_after(db, dialog_id, max_id):
    """Вхідні повідомлення діалогу в базі, новіші за межу прочитання."""
    return await db.scalar(select(func.count()).select_from(MessengerMessage).where(
        MessengerMessage.dialog_id == dialog_id, MessengerMessage.out.is_(False),
        MessengerMessage.telegram_id > (max_id or 0))) or 0


async def merge_read_state(db, dialog, row):
    """Стан прочитання зі знімка Telegram. Межі прочитання лише зростають: знімок, отриманий до того, як діалог
    прочитали (у GramGPT чи в Telegram), не повертає прочитані повідомлення в непрочитані."""
    local = dialog.read_inbox_max_id or 0
    dialog.read_outbox_max_id = max(dialog.read_outbox_max_id or 0, row["read_outbox_max_id"] or 0)
    if (row["read_inbox_max_id"] or 0) >= local or dialog.id is None:
        dialog.read_inbox_max_id = row["read_inbox_max_id"] or 0
        dialog.unread_count, dialog.unread_mark = row["unread_count"], row["unread_mark"]
    else:
        dialog.unread_count = await unread_after(db, dialog.id, local)


class MessengerSync:
    def __init__(self, sessions, adapter, media_dir: Path, pause=None):
        self.sessions, self.adapter, self.media_dir = sessions, adapter, Path(media_dir)
        self.pause = pause
        self.revision = 0
        self.run_task = None
        self.worker = None
        self.state = {"running": False, "account_id": None, "done": 0, "total": 0, "started_at": None,
                      "finished_at": None, "trigger": None}
        self.locks = {}
        self.write_locks = {}
        self.receiver = None
        self.worker_started = None

    # ---------------- стан

    def bump(self):
        self.revision += 1

    def lock(self, account_id):
        return self.locks.setdefault(account_id, asyncio.Lock())

    def write_lock(self, account_id):
        return self.write_locks.setdefault(account_id, asyncio.Lock())

    @property
    def avatar_dir(self):
        return self.media_dir / "avatars"

    async def accounts(self, db, account_ids=None):
        query = select(TelegramAccount).where(TelegramAccount.enabled.is_(True), TelegramAccount.status == "connected")
        if account_ids:
            query = query.where(TelegramAccount.id.in_(account_ids))
        return list(await db.scalars(query.order_by(TelegramAccount.id)))

    async def account_state(self, db, account_id):
        row = await db.get(MessengerAccountState, account_id)
        if row is None:
            row = MessengerAccountState(account_id=account_id)
            db.add(row)
        return row

    async def fail(self, db, account_id, error):
        state = await self.account_state(db, account_id)
        state.attempted_at = utc_now()
        if isinstance(error, DialogSyncError) and error.category == "rate_limit":
            state.error = "rate_limit"
            state.retry_at = await record_flood(db, account_id, error.retry_after)
        elif isinstance(error, DialogSyncError):
            state.error = error.category if error.category in ("unauthorized",) else "telegram_error"
        elif isinstance(error, (TimeoutError, asyncio.TimeoutError)):
            state.error = "timeout"
        else:
            state.error = "network" if isinstance(error, (ConnectionError, OSError)) else "telegram_error"
        await db.commit()
        self.bump()
        return state.error

    # ---------------- один акаунт

    async def sync_account(self, account_id):
        """Один прохід акаунта. Повертає код помилки або None."""
        async with self.lock(account_id):
            async with self.sessions() as db:
                account = await db.get(TelegramAccount, account_id)
                if account is None or not account.enabled or account.status != "connected":
                    return "disconnected"
                if await db.scalar(select(account_restricted(account_id, utc_now()))):
                    state = await self.account_state(db, account_id)
                    state.error, state.attempted_at = "account_restricted", utc_now()
                    await db.commit()
                    return "account_restricted"
                phone = account.phone
                state = await self.account_state(db, account_id)
                own_photo = state.photo_id
                known = dict((await db.execute(select(MessengerDialog.peer_id, MessengerDialog.photo_id).where(
                    MessengerDialog.account_id == account_id, MessengerDialog.avatar_file.is_not(None)))).all())
            try:
                async with asyncio.timeout(TIMEOUT):
                    result = await self.adapter.read_dialogs(phone, avatar_dir=str(self.avatar_dir),
                                                             known_photos=known, own_photo=own_photo)
            except Exception as error:  # noqa: BLE001 — причина зберігається як службовий код
                async with self.sessions() as db:
                    return await self.fail(db, account_id, error)
            stale = []
            async with self.write_lock(account_id), self.sessions() as db:
                current = {dialog.peer_id: dialog for dialog in await db.scalars(select(MessengerDialog).where(
                    MessengerDialog.account_id == account_id))}
                now = utc_now()
                for row in result["dialogs"]:
                    dialog = current.get(row["peer_id"])
                    if dialog is None:
                        dialog = MessengerDialog(account_id=account_id, peer_id=row["peer_id"], last_message_id=0)
                        db.add(dialog)
                        current[row["peer_id"]] = dialog
                    previous_top = dialog.last_message_id or 0
                    for key in ("title", "first_name", "last_name", "username", "phone", "is_bot", "peer_status",
                                "pinned", "archived", "muted"):
                        setattr(dialog, key, row[key])
                    await merge_read_state(db, dialog, row)
                    dialog.photo_id = row["photo_id"]
                    if row["peer_id"] in result.get("avatars", {}):
                        dialog.avatar_file = result["avatars"][row["peer_id"]]
                    elif not row["photo_id"]:
                        dialog.avatar_file = None
                    dialog.synced_at = now
                    top = row.get("top")
                    if top and top["telegram_id"] > previous_top:
                        stale.append((row["peer_id"], previous_top))
                    apply_top(dialog, top)
                state = await self.account_state(db, account_id)
                me = result.get("me") or {}
                if me.get("avatar_file"):
                    state.avatar_file, state.photo_id = me["avatar_file"], me.get("photo_id")
                elif not me.get("photo_id"):
                    state.avatar_file = state.photo_id = None
                account = await db.get(TelegramAccount, account_id)
                if account is not None and me.get("username") is not None and account.username != me["username"]:
                    account.username = me["username"]
                state.synced_at, state.attempted_at, state.error, state.retry_at = now, now, None, None
                await db.commit()
                ids = {peer: current[peer].id for peer, _ in stale}
            self.bump()
            for peer_id, previous_top in stale[:HISTORY_PER_PASS]:
                error = await self.fetch_newer(account_id, phone, ids[peer_id], peer_id, previous_top)
                if error == "rate_limit":
                    return error
            return None

    async def fetch_newer(self, account_id, phone, dialog_id, peer_id, after_id):
        limit = NEW_PAGE if after_id else FIRST_PAGE
        try:
            async with asyncio.timeout(TIMEOUT):
                rows = await self.adapter.read_history(phone, peer_id, min_id=after_id, limit=limit)
        except Exception as error:  # noqa: BLE001
            async with self.sessions() as db:
                return await self.fail(db, account_id, error)
        async with self.write_lock(account_id), self.sessions() as db:
            dialog = await db.get(MessengerDialog, dialog_id)
            if dialog is None:
                return None
            await store_messages(db, dialog, rows)
            if rows:
                if not dialog.oldest_loaded_id or rows[0]["telegram_id"] < dialog.oldest_loaded_id:
                    dialog.oldest_loaded_id = rows[0]["telegram_id"]
                if not after_id and len(rows) < limit:
                    dialog.history_complete = True
                    dialog.first_message_at = rows[0]["date"]
                apply_top(dialog, rows[-1])
            await db.commit()
        self.bump()
        return None

    async def load_older(self, dialog_id):
        """Попередня сторінка історії з Telegram (при прокручуванні вгору). Повертає (додано, кінець історії)."""
        async with self.sessions() as db:
            dialog = await db.get(MessengerDialog, dialog_id)
            account = await db.get(TelegramAccount, dialog.account_id) if dialog else None
            if dialog is None or account is None:
                return 0, True
            if dialog.history_complete:
                return 0, True
            phone, peer_id = account.phone, dialog.peer_id
            oldest = dialog.oldest_loaded_id or await db.scalar(select(func.min(MessengerMessage.telegram_id)).where(
                MessengerMessage.dialog_id == dialog_id)) or 0
            account_id = account.id
        async with self.lock(account_id):
            rows = await self.adapter.read_history(phone, peer_id, max_id=oldest, limit=OLDER_PAGE) if oldest else \
                await self.adapter.read_history(phone, peer_id, limit=FIRST_PAGE)
        async with self.write_lock(account_id), self.sessions() as db:
            dialog = await db.get(MessengerDialog, dialog_id)
            added = await store_messages(db, dialog, rows)
            if rows:
                dialog.oldest_loaded_id = min(rows[0]["telegram_id"], dialog.oldest_loaded_id or rows[0]["telegram_id"])
                apply_top(dialog, rows[-1])
            complete = len(rows) < (OLDER_PAGE if oldest else FIRST_PAGE)
            if complete:
                dialog.history_complete = True
                first = await db.scalar(select(func.min(MessengerMessage.date)).where(
                    MessengerMessage.dialog_id == dialog_id, MessengerMessage.telegram_id.is_not(None)))
                dialog.first_message_at = first
            await db.commit()
        self.bump()
        return added, complete

    # ---------------- усі акаунти

    def running(self):
        return self.run_task is not None and not self.run_task.done()

    def start(self, account_ids=None, trigger="manual"):
        if self.running():
            return False
        self.state = {"running": True, "account_id": None, "done": 0, "total": 0, "started_at": utc_now(),
                      "finished_at": None, "trigger": trigger}
        self.run_task = asyncio.create_task(self.run(account_ids))
        return True

    async def run(self, account_ids=None):
        try:
            async with self.sessions() as db:
                ids = [account.id for account in await self.accounts(db, account_ids)]
            self.state["total"] = len(ids)
            for position, account_id in enumerate(ids):
                pause = PAUSE if self.pause is None else self.pause
                if position and pause:
                    await asyncio.sleep(pause)
                self.state["account_id"] = account_id
                try:
                    await self.sync_account(account_id)
                except Exception:  # noqa: BLE001
                    logger.exception("Синхронізація повідомлень акаунта перервана")
                self.state["done"] += 1
        finally:
            self.state.update(running=False, account_id=None, finished_at=utc_now())
            self.bump()

    async def wait(self):
        if self.run_task is not None:
            await asyncio.gather(self.run_task, return_exceptions=True)

    # ---------------- автоматичний режим

    async def tick(self):
        async with self.sessions() as db:
            settings = await read_setting(db, "sync", DEFAULT_SYNC)
            if not settings["auto"] or await db.scalar(select(emergency_latched())):
                return False
        if self.running():
            return False
        # Перша повна звірка — через interval після запуску: одразу після запуску кожен акаунт звіряє приймач.
        last = self.state.get("finished_at") or self.worker_started
        interval = max(MIN_INTERVAL, int(settings.get("interval") or DEFAULT_SYNC["interval"]))
        if last is not None and utc_now() - last < timedelta(seconds=interval):
            return False
        return self.start(trigger="auto")

    async def loop(self, period=5.0):
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                logger.exception("Автоматична синхронізація повідомлень")
            await asyncio.sleep(period)

    def start_worker(self):
        if self.worker is None or self.worker.done():
            self.worker_started = utc_now()
            self.worker = asyncio.create_task(self.loop())
        if self.receiver is not None:
            self.receiver.start()

    async def stop_worker(self):
        if self.receiver is not None:
            await self.receiver.stop()
        for task in (self.worker, self.run_task):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.worker = None

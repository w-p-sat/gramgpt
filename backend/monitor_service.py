
import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, literal, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from automation_control import account_restricted, automation_allowed
from database import AsyncSessionLocal
from models import (
    CoordinatorRoleWorkHours, CoordinatorTask, MonitoredPost, TelegramAccount, TelegramAccountAvailability,
    TelegramAccountChat, TelegramAccountWorkHours,
    TelegramChannel, TelegramChat, TelegramChatMonitorState, TelegramSourcePermission,
)
from telegram_service import DialogSyncError, get_channel_posts
from post_filter import matches_keywords
from work_hours import work_hours_allow


logger = logging.getLogger(__name__)


def allowed_monitor_channels(account_id: int, channel_ids: list[int]):
    return (
        select(TelegramChannel.id, TelegramChat.telegram_chat_id, TelegramAccount.phone)
        .select_from(TelegramChannel)
        .join(TelegramChat, TelegramChat.telegram_chat_id == TelegramChannel.telegram_chat_id)
        .join(TelegramAccountChat, TelegramAccountChat.telegram_chat_id == TelegramChat.telegram_chat_id)
        .join(TelegramAccount, TelegramAccount.id == TelegramAccountChat.account_id)
        .join(TelegramSourcePermission, TelegramSourcePermission.telegram_chat_id == TelegramChat.telegram_chat_id)
        .outerjoin(TelegramAccountAvailability)
        .where(
            TelegramChannel.id.in_(channel_ids), TelegramAccount.id == account_id, automation_allowed(),
            TelegramAccount.status == "connected", TelegramAccount.enabled.is_(True),
            ~account_restricted(TelegramAccount.id, datetime.now(timezone.utc).replace(tzinfo=None)),
            or_(TelegramAccountAvailability.account_id.is_(None), TelegramAccountAvailability.state == "available"),
            TelegramChat.chat_type.in_(("group", "supergroup", "channel")),
            TelegramAccountChat.active.is_(True), TelegramAccountChat.rights["can_read"].as_boolean().is_(True),
            TelegramSourcePermission.operation == "monitoring", TelegramSourcePermission.allowed.is_(True),
        )
    )


class ChannelMonitor:
    def __init__(self):
        self.running = False
        self.account_id = None
        self.channel_ids = []
        self.task = None
        self.interval = 60
        self.last_error = None
        self.enqueue_classification: Callable[[AsyncSession, int, int, str, str | None], Awaitable[None]] | None = None
        self.comment_mode = "keywords"
        self.keywords = [
            "работа",
            "работе",
            "вакансия",
            "Vollzeit",
            "Jobcenter"
        ]


    async def check_channels(self):
        async with AsyncSessionLocal() as db:
            if self.account_id is None:
                raise RuntimeError(
                    "Не вибрано акаунт для моніторингу"
                )
            if await db.scalar(select(account_restricted(self.account_id, datetime.now(timezone.utc).replace(tzinfo=None)))):
                return

            if not (await db.execute(allowed_monitor_channels(self.account_id, self.channel_ids))).first():
                self.running = False
                return
            hours = await db.get(TelegramAccountWorkHours, self.account_id)
            if hours is None:
                hours = await db.get(CoordinatorRoleWorkHours, "monitoring")
            if hours is not None and not work_hours_allow(hours.timezone, hours.windows, datetime.now(timezone.utc)):
                return
            for channel_id in self.channel_ids:
                access = allowed_monitor_channels(self.account_id, [channel_id])
                source = (await db.execute(access)).one_or_none()
                await db.rollback()
                if source is None:
                    continue
                posts = await get_channel_posts(
                    phone=source.phone, channel=source.telegram_chat_id, limit=10, include_chat_id=True,
                    expected_chat_id=source.telegram_chat_id,
                )
                if (await db.execute(access)).one_or_none() != source:
                    continue
                for post in posts:
                    if post.get("chat_id") == source.telegram_chat_id:
                        await self.save_post(db, channel_id, post)

    async def monitor_task(self, db: AsyncSession, task: CoordinatorTask) -> None:
        access = (
            select(TelegramAccount.phone, TelegramChat.username)
            .select_from(TelegramAccount)
            .outerjoin(TelegramAccountAvailability)
            .join(TelegramAccountChat, TelegramAccountChat.account_id == TelegramAccount.id)
            .join(TelegramChat, TelegramChat.telegram_chat_id == TelegramAccountChat.telegram_chat_id)
            .join(TelegramSourcePermission, TelegramSourcePermission.telegram_chat_id == TelegramChat.telegram_chat_id)
            .where(
                TelegramAccount.id == task.account_id, TelegramAccount.enabled.is_(True),
                TelegramAccount.status == "connected", or_(literal(task.targeted), TelegramAccount.role == "monitoring"),
                or_(TelegramAccountAvailability.account_id.is_(None), TelegramAccountAvailability.state == "available"),
                TelegramChat.telegram_chat_id == task.chat_id,
                TelegramChat.chat_type.in_(("channel", "group", "supergroup")),
                TelegramAccountChat.active.is_(True), TelegramAccountChat.rights["can_read"].as_boolean().is_(True),
                TelegramSourcePermission.operation == "monitoring", TelegramSourcePermission.allowed.is_(True),
            )
        )
        source = (await db.execute(access)).one_or_none()
        if source is None:
            raise ValueError("Monitoring access or permission was revoked")
        latest = await db.get(TelegramChatMonitorState, task.chat_id)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if latest is not None and latest.last_scanned_at >= now - timedelta(seconds=30):
            return
        await db.rollback()

        posts = await get_channel_posts(
            phone=source.phone, channel=task.chat_id, limit=10, include_chat_id=True, expected_chat_id=task.chat_id,
        )
        source = (await db.execute(access)).one_or_none()
        if source is None:
            raise ValueError("Monitoring access or permission was revoked")
        if any(post.get("chat_id") != task.chat_id for post in posts):
            raise ValueError("Unexpected monitoring source identity")
        if posts:
            channel_id = await self._tracked_channel_id(db, task.chat_id, source.username)
            for post in posts:
                if not await self.save_post(db, channel_id, post, enqueue_ai=False):
                    raise OSError("Could not store monitored posts")

        scanned = insert(TelegramChatMonitorState).values(
            telegram_chat_id=task.chat_id, last_scanned_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        await db.execute(scanned.on_conflict_do_update(
            index_elements=[TelegramChatMonitorState.telegram_chat_id],
            set_={"last_scanned_at": scanned.excluded.last_scanned_at},
        ))
        await db.commit()

    async def _tracked_channel_id(self, db: AsyncSession, chat_id: int, username: str | None) -> int:
        tracked_id = await db.scalar(select(TelegramChannel.id).where(
            TelegramChannel.telegram_chat_id == chat_id,
        ).order_by(TelegramChannel.id).limit(1))
        if tracked_id is not None:
            return tracked_id

        reference = username.lower() if username else str(chat_id)
        matching = await db.scalar(select(TelegramChannel).where(func.lower(TelegramChannel.username) == reference))
        if matching is not None and matching.telegram_chat_id not in (None, chat_id):
            reference = str(chat_id)
        elif matching is not None:
            reference = matching.username
        statement = insert(TelegramChannel).values(username=reference, telegram_chat_id=chat_id)
        tracked_id = await db.scalar(statement.on_conflict_do_update(
            index_elements=[TelegramChannel.username],
            set_={"telegram_chat_id": chat_id},
            where=or_(TelegramChannel.telegram_chat_id.is_(None), TelegramChannel.telegram_chat_id == chat_id),
        ).returning(TelegramChannel.id))
        if tracked_id is None:
            raise ValueError("Stored monitoring source identity conflicts")
        await db.commit()
        return tracked_id

    async def save_post(self, db: AsyncSession, channel_id: int, post: dict, *, enqueue_ai: bool = True) -> bool:
        message_id = post["id"]
        raw_text = post.get("text")
        text = raw_text if isinstance(raw_text, str) else ""
        chat_id = post.get("chat_id")
        chat_id = chat_id if type(chat_id) is int else None
        matching = select(MonitoredPost).where(MonitoredPost.post_id == message_id)
        if chat_id is None:
            matching = matching.where(MonitoredPost.channel_id == channel_id)
        else:
            matching = matching.where(or_(
                MonitoredPost.channel_id == channel_id, MonitoredPost.telegram_chat_id == chat_id,
            )).order_by((MonitoredPost.telegram_chat_id == chat_id).desc(), MonitoredPost.id)
        existing = await db.scalar(matching.limit(1))
        changed = existing is None or existing.text != text or (
            chat_id is not None and existing.telegram_chat_id not in (None, chat_id)
        )
        if not changed and (chat_id is None or existing.telegram_chat_id == chat_id):
            return True

        if existing is None:
            db.add(MonitoredPost(channel_id=channel_id, post_id=message_id, text=text, telegram_chat_id=chat_id))
        else:
            existing.text = text
            if chat_id is not None:
                existing.telegram_chat_id = chat_id

        try:
            if enqueue_ai and changed and self.enqueue_classification is not None and chat_id is not None and text.strip():
                await self.enqueue_classification(db, chat_id, message_id, text, post.get("edit_date"))
            await db.commit()
        except IntegrityError:
            await db.rollback()
            logger.info("Monitor post write conflicted; it can be retried on the next scan")
            return False
        except (SQLAlchemyError, PermissionError, ValueError):
            await db.rollback()
            logger.warning("Monitor post write failed; it can be retried on the next scan")
            return False

        if self.comment_mode == "keywords":
            logger.debug("Monitor keyword match=%s", matches_keywords(text, self.keywords))
        return True


    async def run(self):
        while self.running:
            try:
                await self.check_channels()
                self.last_error = None
            except asyncio.CancelledError:
                raise
            except DialogSyncError as error:
                self.last_error = error.category
                if error.category in ("rate_limit", "unauthorized"):
                    self.running = False
                logger.warning("Monitor scan failed")
            except Exception as error:
                self.last_error = type(error).__name__
                logger.warning("Monitor scan failed")

            if self.running:
                await asyncio.sleep(self.interval)

    def start(self):
        if self.task and not self.task.done():
            return False

        self.running = True
        self.task = asyncio.create_task(self.run())
        return True

    async def stop(self):
        self.running = False

        if self.task and not self.task.done():
            self.task.cancel()

            try:
                await self.task
            except asyncio.CancelledError:
                pass

        self.task = None


channel_monitor = ChannelMonitor()

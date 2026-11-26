
import asyncio
import logging
from collections.abc import Awaitable, Callable

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from database import AsyncSessionLocal
from models import MonitoredPost, TelegramChannel, TelegramAccount, TelegramAccountAvailability
from telegram_service import get_channel_posts
from post_filter import matches_keywords


logger = logging.getLogger(__name__)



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

            eligible_phone = select(TelegramAccount.phone).where(
                TelegramAccount.id == self.account_id,
                TelegramAccount.status == "connected",
                TelegramAccount.enabled.is_(True),
                TelegramAccount.role == "monitoring",
                ~select(TelegramAccountAvailability.account_id).where(
                    TelegramAccountAvailability.account_id == TelegramAccount.id,
                    TelegramAccountAvailability.state != "available",
                ).exists(),
            )
            channels = (await db.execute(
                select(TelegramChannel.id, TelegramChannel.username)
                .where(TelegramChannel.id.in_(self.channel_ids))
            )).all()
            await db.rollback()

            for channel_id, username in channels:
                phone = await db.scalar(eligible_phone)
                await db.rollback()
                if phone is None:
                    self.running = False
                    return
                posts = await get_channel_posts(
                    phone=phone, channel=username, limit=10, include_chat_id=True,
                )
                chat_id = next((post["chat_id"] for post in posts if type(post.get("chat_id")) is int), None)
                if chat_id is not None:
                    await db.execute(update(TelegramChannel).where(
                        TelegramChannel.id == channel_id,
                        TelegramChannel.telegram_chat_id.is_distinct_from(chat_id),
                    ).values(telegram_chat_id=chat_id))
                    await db.commit()
                for post in posts:
                    await self.save_post(db, channel_id, post)

    async def save_post(self, db: AsyncSession, channel_id: int, post: dict) -> None:
        message_id = post["id"]
        raw_text = post.get("text")
        text = raw_text if isinstance(raw_text, str) else ""
        existing = await db.scalar(select(MonitoredPost).where(
            MonitoredPost.channel_id == channel_id,
            MonitoredPost.post_id == message_id,
        ))
        chat_id = post.get("chat_id")
        chat_id = chat_id if type(chat_id) is int else None
        changed = existing is None or existing.text != text or (
            chat_id is not None and existing.telegram_chat_id not in (None, chat_id)
        )
        if not changed and (chat_id is None or existing.telegram_chat_id == chat_id):
            return

        if existing is None:
            db.add(MonitoredPost(channel_id=channel_id, post_id=message_id, text=text, telegram_chat_id=chat_id))
        else:
            existing.text = text
            if chat_id is not None:
                existing.telegram_chat_id = chat_id

        try:
            if changed and self.enqueue_classification is not None and chat_id is not None and text.strip():
                await self.enqueue_classification(db, chat_id, message_id, text, post.get("edit_date"))
            await db.commit()
        except IntegrityError:
            await db.rollback()
            logger.info("Monitor post write conflicted; it can be retried on the next scan")
            return
        except (SQLAlchemyError, PermissionError, ValueError):
            await db.rollback()
            logger.warning("Monitor post write failed; it can be retried on the next scan")
            return

        if self.comment_mode == "keywords":
            logger.debug("Monitor keyword match=%s", matches_keywords(text, self.keywords))


    async def run(self):
        while self.running:
            try:
                await self.check_channels()
                self.last_error = None
            except asyncio.CancelledError:
                raise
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

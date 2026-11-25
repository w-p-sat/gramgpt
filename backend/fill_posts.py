
import asyncio
from sqlalchemy import select

from database import AsyncSessionLocal
from models import MonitoredPost, TelegramChannel, TelegramAccount
from telegram_service import get_channel_posts


async def fill_posts():
    async with AsyncSessionLocal() as db:
        account_result = await db.execute(
            select(TelegramAccount).where(
                TelegramAccount.status == "connected"
            )
        )
        account = account_result.scalars().first()

        if not account:
            print("Немає підключеного Telegram-акаунта")
            return

        channels_result = await db.execute(select(TelegramChannel))
        channels = channels_result.scalars().all()

        updated = 0

        for channel in channels:
            posts = await get_channel_posts(
                phone=account.phone,
                channel=channel.username,
                limit=50
            )

            for post in posts:
                result = await db.execute(
                    select(MonitoredPost).where(
                        MonitoredPost.channel_id == channel.id,
                        MonitoredPost.post_id == post["id"]
                    )
                )

                saved_post = result.scalar_one_or_none()

                if saved_post and not saved_post.text:
                    saved_post.text = post.get("text") or ""
                    updated += 1

        await db.commit()
        print(f"Оновлено записів: {updated}")


asyncio.run(fill_posts())

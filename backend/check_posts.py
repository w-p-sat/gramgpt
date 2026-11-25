
import asyncio
from sqlalchemy import select

from database import AsyncSessionLocal
from models import MonitoredPost


async def check_posts():
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(MonitoredPost)
            .order_by(MonitoredPost.id.desc())
            .limit(10)
        )

        posts = result.scalars().all()

        print(f"Знайдено записів: {len(posts)}")

        for post in posts:
            print("--------------------")
            print(f"Channel ID: {post.channel_id}")
            print(f"Post ID: {post.post_id}")
            print(f"Text: {(post.text or '')[:200]}")


asyncio.run(check_posts())

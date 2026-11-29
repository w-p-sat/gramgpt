
import asyncio
from sqlalchemy import select

from database import AsyncSessionLocal
from models import MonitoredPost
from post_filter import matches_keywords


async def preview_matching_posts():
    keywords = ["работа", "работе", "Vollzeit", "Jobcenter"]

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(MonitoredPost)
            .order_by(MonitoredPost.id.desc())
            .limit(10)
        )

        posts = result.scalars().all()

        for post in posts:
            matched = matches_keywords(post.text, keywords)

            print("--------------------")
            print(f"Post ID: {post.post_id}")
            print(f"Підходить: {'ТАК' if matched else 'НІ'}")
            print(f"Текст: {(post.text or '')[:150]}")


if __name__ == "__main__":
    asyncio.run(preview_matching_posts())

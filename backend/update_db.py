
import asyncio
from sqlalchemy import text
from database import engine


async def update_database():
    async with engine.begin() as conn:
        result = await conn.execute(
            text("PRAGMA table_info(monitored_posts)")
        )

        columns = [row[1] for row in result.fetchall()]

        if "text" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE monitored_posts "
                    "ADD COLUMN text VARCHAR NOT NULL DEFAULT ''"
                )
            )
            print("Колонку text успішно додано!")
        else:
            print("Колонка text вже існує!")


asyncio.run(update_database())

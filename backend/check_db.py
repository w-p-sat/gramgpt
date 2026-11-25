
import asyncio

from sqlalchemy import inspect
from database import engine


async def main():
    async with engine.connect() as connection:
        tables = await connection.run_sync(
            lambda conn: inspect(conn).get_table_names()
        )

        print("Tables:", tables)
        print("monitored_posts exists:", "monitored_posts" in tables)

    await engine.dispose()


asyncio.run(main())

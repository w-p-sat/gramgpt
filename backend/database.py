
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase


# Основна папка проєкту
BASE_DIR = Path(__file__).resolve().parent.parent

# Папка для бази даних
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

# Файл бази даних
DATABASE_URL = f"sqlite+aiosqlite:///{DATA_DIR / 'gramgpt.db'}"


# Підключення до бази
engine = create_async_engine(
    DATABASE_URL,
    echo=False
)


@event.listens_for(engine.sync_engine, "connect")
def enable_foreign_keys(connection, _):
    cursor = connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()

# Фабрика сесій
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    expire_on_commit=False
)


# Базовий клас моделей
class Base(DeclarativeBase):
    pass


# Створення таблиць
async def init_db():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        for table in ("telegram_channels", "monitored_posts"):
            columns = await connection.exec_driver_sql(f"PRAGMA table_info({table})")
            if "telegram_chat_id" not in {row[1] for row in columns}:
                await connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN telegram_chat_id INTEGER")
        columns = await connection.exec_driver_sql("PRAGMA table_info(telegram_accounts)")
        account_columns = {row[1] for row in columns}
        if "role" not in account_columns:
            await connection.exec_driver_sql(
                "ALTER TABLE telegram_accounts ADD COLUMN role VARCHAR(10) "
                "CHECK (role IN ('monitoring', 'recruiting'))"
            )
        if "enabled" not in account_columns:
            await connection.exec_driver_sql(
                "ALTER TABLE telegram_accounts ADD COLUMN enabled BOOLEAN NOT NULL DEFAULT 1"
            )
        columns = await connection.exec_driver_sql("PRAGMA table_info(coordinator_tasks)")
        task_columns = {row[1] for row in columns}
        if "chat_id" not in task_columns:
            await connection.exec_driver_sql(
                "ALTER TABLE coordinator_tasks ADD COLUMN chat_id INTEGER "
                "REFERENCES telegram_chats(telegram_chat_id) ON DELETE SET NULL"
            )
        if "account_id" not in task_columns:
            await connection.exec_driver_sql(
                "ALTER TABLE coordinator_tasks ADD COLUMN account_id INTEGER "
                "REFERENCES telegram_accounts(id) ON DELETE SET NULL"
            )
        if "dedupe_key" not in task_columns:
            await connection.exec_driver_sql("ALTER TABLE coordinator_tasks ADD COLUMN dedupe_key VARCHAR(128)")
        for name, definition in (
            ("attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("available_at", "DATETIME"),
            ("last_error", "VARCHAR(24)"),
            ("schedule_id", "INTEGER REFERENCES coordinator_schedules(id) ON DELETE SET NULL"),
            ("publication_id", "INTEGER REFERENCES publication_plans(id)"),
            ("targeted", "BOOLEAN NOT NULL DEFAULT 0"),
        ):
            if name not in task_columns:
                await connection.exec_driver_sql(f"ALTER TABLE coordinator_tasks ADD COLUMN {name} {definition}")
        await connection.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_coordinator_tasks_dedup "
            "ON coordinator_tasks (task_type, dedupe_key)"
        )
        columns = await connection.exec_driver_sql("PRAGMA table_info(coordinator_schedules)")
        if "account_id" not in {row[1] for row in columns}:
            await connection.exec_driver_sql(
                "ALTER TABLE coordinator_schedules ADD COLUMN account_id INTEGER "
                "REFERENCES telegram_accounts(id) ON DELETE CASCADE"
            )
        await connection.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_coordinator_schedules_account_type "
            "ON coordinator_schedules (task_type, account_id)"
        )
        columns = await connection.exec_driver_sql("PRAGMA table_info(classification_jobs)")
        if "catalog_permission_required" not in {row[1] for row in columns}:
            await connection.exec_driver_sql(
                "ALTER TABLE classification_jobs ADD COLUMN catalog_permission_required BOOLEAN NOT NULL DEFAULT 0"
            )
        columns = await connection.exec_driver_sql("PRAGMA table_info(publication_plans)")
        plan_columns = {row[1] for row in columns}
        for name, definition in (
            ("account_id", "INTEGER REFERENCES telegram_accounts(id) ON DELETE SET NULL"),
            ("started_at", "DATETIME"),
            ("telegram_message_id", "INTEGER"),
        ):
            if name not in plan_columns:
                await connection.exec_driver_sql(f"ALTER TABLE publication_plans ADD COLUMN {name} {definition}")
        columns = await connection.exec_driver_sql("PRAGMA table_info(candidate_inquiries)")
        if "inquiry_key" not in {row[1] for row in columns}:
            await connection.exec_driver_sql("ALTER TABLE candidate_inquiries ADD COLUMN inquiry_key VARCHAR(64)")
        await connection.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_candidate_inquiries_key ON candidate_inquiries (inquiry_key)"
        )


# Закриття підключення
async def close_db():
    await engine.dispose()

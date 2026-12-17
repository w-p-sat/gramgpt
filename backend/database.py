
import asyncio
from contextlib import closing
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from backup_sqlite import create_backup, read_only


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
    connection.create_function("gramgpt_casefold", 1, lambda value: value.casefold() if value else "", deterministic=True)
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


def backup_pending_migration(path: Path):
    if not path.is_file() or path.stat().st_size == 0:
        return
    with closing(read_only(path)) as connection:
        schema = connection.execute("SELECT name, type FROM sqlite_master").fetchall()
        names = {name for name, _ in schema}
        pending = any(
            not {column.name for column in table.columns}.issubset(
                row[1] for row in connection.execute(f'PRAGMA table_info("{table.name}")')
            )
            for table in Base.metadata.tables.values()
        )
        pending |= not {
            "ix_coordinator_tasks_dedup",
            "ix_coordinator_tasks_account_load",
            "ix_coordinator_schedules_account_type",
            "ix_candidate_inquiries_key",
            "ix_message_author_records_author_time",
        }.issubset(names)
    if pending:
        create_backup(path, path.parent / "backups")


async def migrate_parser_cooldown(connection):
    # Older versions stored the last account wait as a coordinator-wide pause.
    # Only reclassify a unique, targeted Parser task with an exact matching deadline and audit event.
    match = """FROM coordinator_control c JOIN coordinator_tasks t ON t.available_at=c.paused_until
        JOIN coordinator_task_activity a ON a.task_id=t.id AND a.attempt=t.attempts
        WHERE c.id=1 AND c.pause_reason='rate_limit' AND c.paused_until IS NOT NULL
          AND t.task_type='group_search' AND t.targeted=1 AND t.account_id IS NOT NULL
          AND t.last_error='rate_limit' AND a.error_category='rate_limit' AND a.account_id=t.account_id
          AND EXISTS(SELECT 1 FROM group_search_runs r WHERE r.task_id=t.id AND r.account_id=t.account_id)
          AND (SELECT count(*) FROM coordinator_tasks other
               WHERE other.available_at=c.paused_until AND other.last_error IN ('rate_limit','flood_wait','slow_mode'))=1"""
    await connection.exec_driver_sql(f"""INSERT INTO coordinator_restrictions
        (scope,subject_id,operation,retry_at,reason,task_id)
        SELECT 'account',t.account_id,'',c.paused_until,'rate_limit',t.id {match}
        ON CONFLICT(scope,subject_id,operation) DO UPDATE SET retry_at=excluded.retry_at,
            reason=excluded.reason,task_id=excluded.task_id WHERE excluded.retry_at>coordinator_restrictions.retry_at""")
    await connection.exec_driver_sql(f"""DELETE FROM coordinator_control WHERE id=1 AND EXISTS(
        SELECT 1 {match})""")


# Створення таблиць
async def init_db():
    db_file = engine.url.database
    if db_file and db_file != ":memory:":
        await asyncio.to_thread(backup_pending_migration, Path(db_file))
        async with engine.connect() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    async with engine.begin() as connection:
        restrictions_present = (await connection.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coordinator_restrictions'"
        )).scalar()
        await connection.run_sync(Base.metadata.create_all)
        # Індекс авторів доповнено часом повідомлення (перша/остання активність); старий двоколонковий зайвий.
        await connection.exec_driver_sql("DROP INDEX IF EXISTS ix_message_author_records_author")
        await connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_message_author_records_author_time "
                                         "ON message_author_records (job_id, author_id, sent_at)")
        for table in ("telegram_channels", "monitored_posts"):
            columns = await connection.exec_driver_sql(f"PRAGMA table_info({table})")
            if "telegram_chat_id" not in {row[1] for row in columns}:
                await connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN telegram_chat_id INTEGER")
        mailing_columns = await connection.exec_driver_sql("PRAGMA table_info(mailing_profiles)")
        mailing_fields = {row[1] for row in mailing_columns}
        if mailing_fields:
            for name in ("created_at", "updated_at"):
                if name not in mailing_fields:
                    await connection.exec_driver_sql(f"ALTER TABLE mailing_profiles ADD COLUMN {name} DATETIME")
        approvals = await connection.exec_driver_sql("PRAGMA table_info(mailing_source_approvals)")
        approval_fields = {row[1] for row in approvals}
        if approval_fields:
            for name in ("allow_document", "allow_sticker"):
                if name not in approval_fields:
                    await connection.exec_driver_sql(
                        f"ALTER TABLE mailing_source_approvals ADD COLUMN {name} BOOLEAN NOT NULL DEFAULT 0"
                    )
        languages = await connection.exec_driver_sql("PRAGMA table_info(mailing_group_languages)")
        language_fields = {row[1] for row in languages}
        for name in ("method", "reason"):
            if language_fields and name not in language_fields:
                await connection.exec_driver_sql(f"ALTER TABLE mailing_group_languages ADD COLUMN {name} VARCHAR")
        slots = await connection.exec_driver_sql("PRAGMA table_info(mailing_slots)")
        slot_fields = {row[1] for row in slots}
        if slot_fields and "text_format" not in slot_fields:
            await connection.exec_driver_sql(
                "ALTER TABLE mailing_slots ADD COLUMN text_format VARCHAR NOT NULL DEFAULT 'plain'"
            )
        if slot_fields and "deleted_confirmed_at" not in slot_fields:
            await connection.exec_driver_sql("ALTER TABLE mailing_slots ADD COLUMN deleted_confirmed_at DATETIME")
        for name, kind in (("failure_reason", "VARCHAR"), ("check_state", "VARCHAR"), ("check_after", "DATETIME"),
                           ("checked_at", "DATETIME"), ("check_attempts", "INTEGER NOT NULL DEFAULT 0"),
                           ("telegram_error", "VARCHAR"), ("topic_id", "INTEGER")):
            if slot_fields and name not in slot_fields:
                await connection.exec_driver_sql(f"ALTER TABLE mailing_slots ADD COLUMN {name} {kind}")
        if slot_fields:
            await connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_mailing_slots_check_after ON mailing_slots (check_after)"
            )
        for table, additions in (("telegram_chats", (("forum", "BOOLEAN"),)),
                                 ("mailing_runs", (("paused_at", "DATETIME"),)),
                                 ("mailing_slots", (("reconcile_result", "VARCHAR"), ("reconciled_at", "DATETIME"))),
                                 ("telegram_account_antispam", (("flood_until", "DATETIME"), ("operation", "VARCHAR(32)"),
                                                                ("reply_text", "VARCHAR(1000)"))),
                                 ("telegram_account_antispam_events", (("previous_state", "VARCHAR(24)"),
                                                                        ("operation", "VARCHAR(32)"))),
                                 ("account_profile_templates", (("first_name", "VARCHAR(200)"),
                                                                ("last_name", "VARCHAR(200)"),
                                                                ("photo_id", "VARCHAR(64)"), ("mode", "VARCHAR(16)"),
                                                                ("link_append", "BOOLEAN")))):
            present = {row[1] for row in await connection.exec_driver_sql(f"PRAGMA table_info({table})")}
            for name, kind in additions:
                if present and name not in present:
                    await connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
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
        if "username" not in account_columns:
            await connection.exec_driver_sql("ALTER TABLE telegram_accounts ADD COLUMN username VARCHAR(100)")
        for action, condition in (("INSERT", ""), ("UPDATE", "WHEN NEW.state IS NOT OLD.state")):
            await connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS account_availability_{action.lower()}
                AFTER {action} ON telegram_account_availability {condition}
                BEGIN
                    INSERT INTO telegram_account_status_events(account_id,state,source,checked_at)
                    VALUES(NEW.account_id,NEW.state,'telegram_check',NEW.checked_at);
                END""")
        for action, condition in (("INSERT", ""), ("UPDATE", "WHEN NEW.status IS NOT OLD.status OR NEW.enabled IS NOT OLD.enabled")):
            await connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS account_connection_{action.lower()}
                AFTER {action} ON telegram_accounts {condition}
                BEGIN
                    INSERT INTO telegram_account_status_events(account_id,state,source,checked_at)
                    VALUES(NEW.id,CASE WHEN NEW.enabled THEN NEW.status ELSE 'disabled' END,'local',CURRENT_TIMESTAMP);
                END""")
        for action in ("INSERT", "UPDATE"):
            await connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS account_restriction_{action.lower()}
                AFTER {action} ON coordinator_restrictions
                WHEN NEW.scope='account' AND NEW.recovered_at IS NULL
                BEGIN
                    INSERT INTO telegram_account_status_events(account_id,state,source,checked_at)
                    VALUES(NEW.subject_id,NEW.reason,'coordinator',CURRENT_TIMESTAMP);
                END""")
        if "mailing_country" not in account_columns:
            await connection.exec_driver_sql("ALTER TABLE telegram_accounts ADD COLUMN mailing_country VARCHAR(100)")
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
            ("module", "VARCHAR(24)"),
            ("attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("available_at", "DATETIME"),
            ("last_error", "VARCHAR(24)"),
            ("schedule_id", "INTEGER REFERENCES coordinator_schedules(id) ON DELETE SET NULL"),
            ("publication_id", "INTEGER REFERENCES publication_plans(id)"),
            ("targeted", "BOOLEAN NOT NULL DEFAULT 0"),
        ):
            if name not in task_columns:
                await connection.exec_driver_sql(f"ALTER TABLE coordinator_tasks ADD COLUMN {name} {definition}")
        if not restrictions_present:
            await migrate_parser_cooldown(connection)
        await connection.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_coordinator_tasks_dedup "
            "ON coordinator_tasks (task_type, dedupe_key)"
        )
        await connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_coordinator_tasks_account_load ON coordinator_tasks (account_id,status)"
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
        await connection.exec_driver_sql(
            "UPDATE classification_jobs SET catalog_permission_required=1 "
            "WHERE catalog_permission_required=0 AND status IN ('pending', 'processing')"
        )
        columns = await connection.exec_driver_sql("PRAGMA table_info(neuro_automation_settings)")
        if "draft_use_gemini" not in {row[1] for row in columns}:
            await connection.exec_driver_sql(
                "ALTER TABLE neuro_automation_settings ADD COLUMN draft_use_gemini BOOLEAN NOT NULL DEFAULT 0"
            )
        columns = await connection.exec_driver_sql("PRAGMA table_info(parser_run_sources)")
        parser_columns = {row[1] for row in columns}
        if parser_columns and "duplicates" not in parser_columns:
            await connection.exec_driver_sql("ALTER TABLE parser_run_sources ADD COLUMN duplicates INTEGER")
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

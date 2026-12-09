import asyncio
import logging
import sqlite3
from contextlib import closing
from time import time
from uuid import uuid4


LEASE_SECONDS = 120
INTERVAL_SECONDS = 10
# Assigning candidates to verification re-reads the whole web queue (about a second of CPU);
# verification runs one task at a time under the shared Telegram pace, so 30 s is soon enough.
INTERVALS = {"telegram_dispatch": 30}


def sqlite_busy(error):
    cause = getattr(error, "orig", error)
    code = getattr(cause, "sqlite_errorcode", None)
    return isinstance(cause, sqlite3.OperationalError) and code is not None and (
        code & 0xFF
    ) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def register(path, kind):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS parser_dispatch (
            kind TEXT PRIMARY KEY, due_at REAL NOT NULL, owner TEXT,
            lease_until REAL NOT NULL DEFAULT 0, last_result TEXT
        )""")
        db.execute("INSERT OR IGNORE INTO parser_dispatch(kind,due_at) VALUES(?,0)", (kind,))


def claim(path, kind, owner):
    instant = time()
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        return bool(db.execute("""UPDATE parser_dispatch SET owner=?, lease_until=?
            WHERE kind=? AND due_at<=? AND lease_until<=?""",
            (owner, instant + LEASE_SECONDS, kind, instant, instant)).rowcount)


def renew(path, kind, owner):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("UPDATE parser_dispatch SET lease_until=? WHERE kind=? AND owner=?",
                   (time() + LEASE_SECONDS, kind, owner))


def finish(path, kind, owner, result):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("""UPDATE parser_dispatch SET owner=NULL, lease_until=0, due_at=?, last_result=?
            WHERE kind=? AND owner=?""", (time() + INTERVALS.get(kind, INTERVAL_SECONDS), result, kind, owner))


async def run_periodic(path, kind, stop, operation):
    logger = logging.getLogger(__name__)
    owner = uuid4().hex
    registered = False

    async def heartbeat():
        while True:
            await asyncio.sleep(LEASE_SECONDS / 4)
            try:
                await asyncio.to_thread(renew, path, kind, owner)
            except sqlite3.Error as error:
                logger.error("Помилка подовження завдання парсера %s (%s)", kind, type(error).__name__)

    while not stop.is_set():
        try:
            if not registered:
                await asyncio.to_thread(register, path, kind)
                registered = True
            if await asyncio.to_thread(claim, path, kind, owner):
                pulse = asyncio.create_task(heartbeat())
                result = "completed"
                try:
                    await operation()
                except Exception as error:
                    result = type(error).__name__
                    logger.error("Помилка завдання парсера %s (%s)", kind, result)
                finally:
                    pulse.cancel()
                    await asyncio.gather(pulse, return_exceptions=True)
                await asyncio.to_thread(finish, path, kind, owner, result)
        except sqlite3.Error as error:
            logger.error("Помилка черги парсера %s (%s)", kind, type(error).__name__)
        try:
            await asyncio.wait_for(stop.wait(), INTERVALS.get(kind, INTERVAL_SECONDS))
        except TimeoutError:
            continue

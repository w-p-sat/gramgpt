"""Офлайн-симуляція 24 годин роботи Parser V3 на синтетичному світі груп.

Без Telegram: пошук відповідає зі штучного набору груп. Перевіряє адаптацію стратегії, відсутність
повторів, дотримання спільного темпу, FloodWait, збої мережі, перезапуски та очікування нових даних.
"""
import hashlib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import models  # noqa: F401  registers tables
from database import Base
from group_discovery_models import NativeSearchHistory
from models import AutomationControl
from parser_geography import mentioned_countries
from parser_native_plan import EXHAUST_TRIALS, canonical, plan_phrases, template_of, yield_model
from parser_targets import terms
from parser_telegram_load import (
    BASE_GLOBAL, ParserCoolingDown, ParserRpcMinute, apply_cooldown, reserve_rpc,
)
from test_parser_telegram_load import START, VirtualClock

OPTIONS = {"queries": ["українці"], "target": {
    "keywords": ["українці", "робота", "pesel ukr", "карта побиту", "барахолка"], "countries": ["Польща"],
    "telegram_search": "contacts"}}
# Templates that really lead to groups in the synthetic world; the rest return nothing.
PRODUCTIVE = {"українці": 3, "робота": 2, "чат": 1, "сантехнік": 2}


def world(key):
    """Group ids Telegram would return for a phrase: only productive templates with a city."""
    template = template_of(key)
    places = [word for word in key.split() if mentioned_countries(word)]
    if template not in PRODUCTIVE or not places:
        return set()
    seed = int(hashlib.sha1(places[0].encode()).hexdigest()[:6], 16)
    return {f"{template}:{seed % 997}:{index}" for index in range(PRODUCTIVE[template])}


class DaySimulation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.directory.name) / 'day.db'}")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as db:
            db.add(AutomationControl(id=1, enabled=True, emergency_stopped=False))
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.directory.cleanup()

    async def history(self):
        async with self.sessions() as db:
            rows = (await db.execute(select(
                NativeSearchHistory.phrase_key, NativeSearchHistory.new_groups, NativeSearchHistory.confirmed_new,
                NativeSearchHistory.completed_at))).all()
        return rows

    async def plan(self, options, instant):
        rows = await self.history()
        async with self.sessions() as db:  # statistics come from storage, as after every restart
            model = await yield_model(db, 1, "contacts")
        outcomes = [(key, len(world(key)), new, confirmed, at) for key, new, confirmed, at in rows]
        assert len(model.templates) == len({template_of(key) for key, *_ in rows})
        return plan_phrases(options, {key: confirmed for key, _, confirmed, _ in rows}, set(), expand=True,
                            limit=24, outcomes=outcomes, instant=instant.replace(tzinfo=timezone.utc))[0]

    async def test_day_of_autonomous_search(self):
        clock = VirtualClock(START)
        found, executed, waits, refills = set(), [], [], 0
        options = OPTIONS
        floods, network, pauses = {40, 160}, 0, []
        end = START + timedelta(hours=24)
        queue, attempts = [], 0
        while clock.instant < end:
            if not queue:
                queue = await self.plan(options, clock.instant)
                refills += 1
                if not queue:
                    waits.append(clock.instant)
                    if len(waits) == 1:
                        # New data arrives while waiting: a word learned from confirmed groups.
                        options = {**OPTIONS, "target": {**OPTIONS["target"],
                                                         "keywords": [*OPTIONS["target"]["keywords"], "сантехнік"]}}
                    await clock.sleep(1800)
                    continue
            phrase = queue[0]
            try:
                await reserve_rpc(self.sessions, 1 + len(executed) % 3, "native", ["SearchRequest"],
                                  clock=clock, sleep=clock.sleep, budget=timedelta(seconds=50))
            except ParserCoolingDown as pause:
                await clock.sleep(max(1, (pause.until - clock.instant).total_seconds()))
                continue
            if len(executed) in floods:
                floods.discard(len(executed))
                pauses.append(clock.instant)
                async with self.sessions() as db:
                    await apply_cooldown(db, 1, clock.instant + timedelta(minutes=20), clock.instant)
                    await db.commit()
                continue  # the phrase stays queued and runs after the pause
            attempts += 1
            if attempts % 41 == 7:
                network += 1
                await clock.sleep(300)  # connection lost: retried later, nothing recorded
                continue
            queue.pop(0)
            key = terms(phrase)
            groups = world(key)
            new = groups - found
            found |= new
            executed.append(key)
            async with self.sessions() as db:
                db.add(NativeSearchHistory(preset_id=1, mode="contacts", phrase_key=key, phrase=phrase,
                                           completed_at=clock.instant.replace(tzinfo=timezone.utc).isoformat(),
                                           new_groups=len(new), confirmed_new=len(new),
                                           metrics={"telegram": {"returned": len(groups)}}))
                await db.commit()
            await clock.sleep(2)

        # No phrase, nor the same words in another order, ran twice.
        self.assertEqual(len({canonical(key) for key in executed}), len(executed))
        # Templates that never found anything were retired after a bounded number of tries.
        for template in ("pesel ukr", "карта побиту", "барахолка"):
            self.assertLessEqual(sum(template_of(key) == template for key in executed), EXHAUST_TRIALS + 3, template)
        # The exhausted search waited and resumed once new data appeared.
        self.assertTrue(waits)
        self.assertTrue(any(template_of(key) == "сантехнік" for key in executed))
        self.assertGreater(len(found), 100)
        self.assertGreater(network, 0)
        # The shared pace held for the whole day, including after both FloodWait pauses.
        async with self.sessions() as db:
            minutes = list(await db.scalars(select(ParserRpcMinute)))
        per_minute = {}
        for row in minutes:
            per_minute[row.minute] = per_minute.get(row.minute, 0) + row.calls
        self.assertLessEqual(max(per_minute.values()), 60 // BASE_GLOBAL + 1)
        self.assertFalse(floods)
        # Nothing was requested during a pause: the next call came only after its end.
        for paused in pauses:
            self.assertFalse([row for row in minutes if paused + timedelta(minutes=1) <= row.minute < paused + timedelta(minutes=19)])


if __name__ == "__main__":
    unittest.main()

"""Офлайн-тести генерації нативних пошукових фраз Parser V3 (без звернень до Telegram)."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import models  # noqa: F401  registers tables
from database import Base
from group_discovery_models import AUTOMATIC_PRESET, NATIVE_CONTINUOUS, NativeSearchHistory
from parser_geography import infer_country, mentioned_countries
from parser_native_plan import (
    EXHAUST_TRIALS, RETEST_AFTER, YieldModel, plan_phrases, predicted_yield, prune_queue, template_of, word_scores,
)
from parser_query_expansion import FALLBACK_CITIES, MAX_GENERATED_WORDS
from parser_targets import terms

OPTIONS = {
    "queries": ["українці в Польщі", "PESEL UKR Польшча warszawa", "українці"],
    "target": {"keywords": ["українці в Польщі", "переїзд з Польщі", "возвращение из Польши", "українці"],
               "countries": ["Польща", "Polska"]},
}


class NativePlanTests(unittest.TestCase):
    def plan(self, history=(), **kwargs):
        return plan_phrases(OPTIONS, {terms(phrase): 0 for phrase in history}, set(), expand=True, **kwargs)[0]

    def test_generated_phrases_stay_short(self):
        base = {terms(query) for query in OPTIONS["queries"]}
        generated = [phrase for phrase in self.plan() if terms(phrase) not in base]
        self.assertTrue(generated)
        self.assertTrue(all(len(terms(phrase).split()) <= MAX_GENERATED_WORDS for phrase in generated), generated)

    def test_seed_naming_a_place_in_any_case_gets_no_extra_geography(self):
        for phrase in self.plan():
            key = terms(phrase)
            for seed in ("переїзд з польщі", "возвращение из польши"):
                if key.startswith(seed + " "):
                    self.assertFalse(mentioned_countries(key.removeprefix(seed)), phrase)
        self.assertEqual(infer_country("возвращение из Польши"), "PL")
        self.assertEqual(mentioned_countries("з Польщі в Нідерланди"), frozenset({"PL", "NL"}))

    def test_country_without_cities_uses_polish_city_list_first(self):
        self.assertGreater(len(FALLBACK_CITIES["PL"]), 40)
        base = {terms(query) for query in OPTIONS["queries"] + OPTIONS["target"]["keywords"]}
        variants = [phrase for phrase in self.plan()
                    if terms(phrase).startswith("українці ") and terms(phrase) not in base]
        cities = {terms(city) for city in FALLBACK_CITIES["PL"]}
        first = terms(variants[0]).removeprefix("українці ").strip()
        self.assertIn(first, cities | {"чат", "група", "group chat", "community"})
        self.assertTrue({"українці гданськ", "українці познань"} & {terms(phrase) for phrase in variants})

    def test_long_preset_phrases_are_deferred_not_dropped(self):
        everything = self.plan()
        self.assertEqual(everything[-1], "PESEL UKR Польшча warszawa")
        self.assertNotIn("PESEL UKR Польшча warszawa", self.plan(limit=5))

    def test_executed_phrases_are_not_repeated(self):
        first = self.plan(limit=10)
        second = self.plan(history=first, limit=10)
        self.assertFalse({terms(phrase) for phrase in first} & {terms(phrase) for phrase in second})

    def test_words_that_found_groups_rank_first_and_batches_mix_words(self):
        outcomes = [("українці гданськ", 9, 3, 2), ("переїзд варшава", 0, 0, 0), ("переїзд краків", 0, 0, 0)]
        scores, prior = word_scores(outcomes)
        self.assertGreater(predicted_yield("українці познань", scores, prior),
                           predicted_yield("переїзд познань", scores, prior))
        # An untried word is explored before a word that repeatedly found nothing.
        self.assertGreater(predicted_yield("барахолка познань", scores, prior),
                           predicted_yield("переїзд познань", scores, prior))
        history = {key: confirmed for key, _, _, confirmed in outcomes}
        batch = plan_phrases(OPTIONS, history, set(), expand=True, limit=12, outcomes=outcomes)[0]
        self.assertEqual(terms(batch[0]).split()[0], "українці")
        qualifiers = [terms(phrase).split()[-1] for phrase in batch]
        self.assertEqual(len(set(qualifiers)), len(qualifiers))

    def test_template_ignores_place_names(self):
        self.assertEqual(template_of("pesel ukr radom"), "pesel ukr")
        self.assertEqual(template_of("чат wrocław"), template_of("чат познань"))


NOW = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
CITIES = ["варшава", "краків", "гданськ", "познань", "лодзь", "люблін", "вроцлав", "щецин", "радом", "торунь"]


def dead(template, count=EXHAUST_TRIALS, at=NOW):
    return [(f"{template} {city}", 0, 0, 0, at.isoformat()) for city in CITIES[:count]]


class AdaptiveStrategyTests(unittest.TestCase):
    def batch(self, outcomes, limit=12):
        history = {key: confirmed for key, _, _, confirmed, _ in outcomes}
        return plan_phrases(OPTIONS, history, set(), expand=True, limit=limit, outcomes=outcomes, instant=NOW)

    def test_retired_template_is_not_planned_and_productive_one_leads(self):
        outcomes = [*dead("переїзд з польщі"), ("українці гданськ", 9, 3, 3, NOW.isoformat())]
        phrases, _, filtered = self.batch(outcomes)
        self.assertFalse([phrase for phrase in phrases if template_of(terms(phrase)) == "переїзд з польщі"])
        self.assertGreater(filtered, 0)
        self.assertEqual(template_of(terms(phrases[0])), "українці")

    def test_retired_template_gets_one_retest_after_quiet_period(self):
        outcomes = dead("українці", at=NOW - RETEST_AFTER - timedelta(days=1))
        phrases = self.batch(outcomes, limit=24)[0]
        self.assertEqual(sum(template_of(terms(phrase)) == "українці" for phrase in phrases), 1)

    def test_batch_reserves_slots_for_short_untested_patterns(self):
        options = {"queries": ["українці"], "target": {"keywords": ["українці", "барахолка", "оренда"],
                                                       "countries": ["Польща"]}}
        outcomes = [(f"українці {city}", 9, 2, 2, NOW.isoformat()) for city in CITIES[:6]]
        history = {key: confirmed for key, _, _, confirmed, _ in outcomes}
        phrases = plan_phrases(options, history, set(), expand=True, limit=12, outcomes=outcomes, instant=NOW)[0]
        self.assertEqual(template_of(terms(phrases[0])), "українці")
        model = YieldModel(outcomes, NOW)
        fresh = [phrase for phrase in phrases if model.tries(terms(phrase)) < 3 and len(terms(phrase).split()) <= 2]
        self.assertGreaterEqual(len(fresh), 3, phrases)

    def test_successive_batches_never_repeat_a_phrase(self):
        outcomes, seen = [], set()
        for _ in range(5):
            phrases = self.batch(outcomes)[0]
            keys = {terms(phrase) for phrase in phrases}
            self.assertFalse(keys & seen)
            seen |= keys
            outcomes += [(key, 0, 0, 0, NOW.isoformat()) for key in keys]


class QueuePruningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite://")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_retired_phrases_leave_queue_but_stay_in_run_history(self):
        async with self.sessions() as db:
            for key, returned, new, confirmed, at in [*dead("pesel ukr"), ("чат вроцлав", 7, 3, 3, NOW.isoformat())]:
                db.add(NativeSearchHistory(preset_id=4, mode="contacts", phrase_key=key, phrase=key, completed_at=at,
                                           new_groups=new, confirmed_new=confirmed, metrics={"telegram": {"returned": returned}}))
            await db.commit()
        run = SimpleNamespace(filters={AUTOMATIC_PRESET: 4, NATIVE_CONTINUOUS: True}, position=1, counters={},
                              queries=["done", "PESEL UKR Kalisz", "чат Łódź", "PESEL UKR Radom", "барахолка Gdańsk"])
        async with self.sessions() as db:  # a fresh session: statistics come from storage, as after a restart
            dropped = await prune_queue(db, run, NOW)
        self.assertEqual(dropped, ["PESEL UKR Kalisz", "PESEL UKR Radom"])
        self.assertEqual(run.queries, ["done", "чат Łódź", "барахолка Gdańsk"])
        self.assertEqual([entry["phrase"] for entry in run.counters["dropped_queries"]], dropped)
        run.filters[NATIVE_CONTINUOUS] = False
        run.queries.append("PESEL UKR Opole")
        async with self.sessions() as db:
            self.assertEqual(await prune_queue(db, run, NOW), [])


if __name__ == "__main__":
    unittest.main()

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
    EXHAUST_TRIALS, REFRESH_AFTER, RETEST_AFTER, YieldModel, plan_phrases, predicted_yield, prune_queue, template_of, word_scores,
)
from parser_query_expansion import FALLBACK_CITIES, MAX_GENERATED_WORDS, content_words, script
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
        self.assertTrue(all(len(content_words(terms(phrase))) <= MAX_GENERATED_WORDS for phrase in generated), generated)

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
        variants = [phrase for phrase in self.plan()  # variants of the seed «українці», not of «українці в Польщі»
                    if terms(phrase).startswith("українці ") and not terms(phrase).startswith("українці в польщі")
                    and terms(phrase) not in base]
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
        cities = {terms(city) for city in FALLBACK_CITIES["PL"]}
        qualifiers = [terms(phrase).split()[-1] for phrase in batch if terms(phrase).split()[-1] in cities]
        self.assertGreater(len(qualifiers), 3)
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

    async def test_refreshed_phrase_keeps_one_row_with_growing_totals(self):
        from sqlalchemy import select
        from parser_native_plan import store_phrase
        async with self.sessions() as db:
            await store_phrase(db, 5, "contacts", "работа в Польше", "2026-12-01T00:00:00+00:00",
                               {"new": 3, "confirmed_new": 1, "telegram": {"returned": 9}})
            await store_phrase(db, 5, "contacts", "работа в польше", "2026-12-09T00:00:00+00:00",
                               {"new": 2, "confirmed_new": 0, "telegram": {"returned": 7}})
            await db.commit()
            rows = (await db.scalars(select(NativeSearchHistory))).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].new_groups, rows[0].confirmed_new, rows[0].completed_at),
                         (5, 1, "2026-12-09T00:00:00+00:00"))
        self.assertEqual(rows[0].metrics["telegram"]["returned"], 7)

    async def test_continuous_run_of_edited_preset_ends_instead_of_waiting_forever(self):
        from group_discovery_models import GroupSearchPreset, GroupSearchRun
        from group_discovery_service import refill_continuous, wait_for_data
        async with self.sessions() as db:
            db.add(GroupSearchPreset(id=5, name="p", options={"queries": ["вахта"], "target": {"keywords": ["вахта"]}}))
            run = GroupSearchRun(queries=["вахта"], position=1, status="running", started_at=NOW.isoformat(), counters={},
                                 filters={AUTOMATIC_PRESET: 5, NATIVE_CONTINUOUS: True, "target": {"keywords": ["інше"]}})
            db.add(run)
            await db.flush()
            self.assertFalse(await refill_continuous(db, run))
            wait_for_data(run, NOW)
            self.assertEqual((run.status, run.counters["waiting_reason"]), ("completed", "preset_changed"))
            self.assertNotIn("retry_not_before", run.counters)


# Як пресет №5: «за кордоном» без власних країн, громадяни РФ і РБ, лише трислівні ключові фрази.
ABROAD = {
    "queries": ["работа за границей", "вахта в Европе", "сезонные вакансии"],
    "target": {"keywords": ["работа за границей", "вахта в Европе", "вакансии для граждан России",
                            "вакансии для граждан Беларуси"],
               "categories": {"Русскоязычные": ["работа для русскоязычных"], "Сезонная работа": ["сезонные вакансии"]},
               "languages": ["ru"]},
}


class AbroadPresetTests(unittest.TestCase):
    def plan(self, history=(), **kwargs):
        return plan_phrases(ABROAD, {terms(phrase): 0 for phrase in history}, set(), expand=True, **kwargs)

    def test_exhausted_keywords_expand_to_destinations_not_origins(self):
        base = [*ABROAD["queries"], *ABROAD["target"]["keywords"], "работа для русскоязычных"]
        phrases, skipped, filtered = self.plan(history=base)
        keys = {terms(phrase) for phrase in phrases}
        self.assertGreater(len(keys), 60)
        self.assertTrue({"работа в польше", "работа в германии", "вахта в чехии", "работа в израиле"} <= keys)
        # «В Европе» — лише європейські країни; країни громадянства з пресету не стають напрямком.
        self.assertNotIn("вахта в израиле", keys)
        self.assertFalse([key for key in keys if mentioned_countries(key) & {"RU", "BY"} and "граждан" not in key])
        self.assertFalse(keys & {terms(phrase) for phrase in base})
        self.assertGreater(skipped, 0)

    def test_prepositions_do_not_count_against_phrase_length(self):
        self.assertEqual(content_words("работа за границей с проживанием"), ["работа", "границей", "проживанием"])
        keys = {terms(phrase) for phrase in self.plan()[0]}
        self.assertIn("работа за границей чат", keys)
        self.assertTrue(all(len(content_words(key)) <= MAX_GENERATED_WORDS
                            for key in keys - {terms(query) for query in ABROAD["queries"]}))

    def test_generated_phrases_keep_grammar_and_one_alphabet(self):
        keys = {terms(phrase) for phrase in self.plan()[0]}
        for broken in ("сезонные работа", "сезонные трудоустройство", "вакансии для граждан россия",
                       "работа для русскоязычных русскоязычные"):
            self.assertNotIn(broken, keys)
        self.assertIn("трудоустройство за границей", keys)
        self.assertTrue(all(script(key) != "mixed" for key in keys), [key for key in keys if script(key) == "mixed"])

    def test_productive_phrases_are_refreshed_only_when_nothing_new_is_left(self):
        old = (NOW - REFRESH_AFTER - timedelta(days=1)).isoformat()
        everything = self.plan()[0]
        outcomes = [(terms(phrase), 0, 0, 0, NOW.isoformat()) for phrase in everything]
        outcomes[0] = (terms(everything[0]), 8, 2, 0, old)
        outcomes[1] = (terms(everything[1]), 9, 0, 0, NOW.isoformat())  # ran recently: waits
        outcomes[2] = (terms(everything[2]), 0, 0, 0, old)              # never returned groups
        history = {key: 0 for key, *_ in outcomes}
        phrases = plan_phrases(ABROAD, history, set(), expand=True, limit=24, outcomes=outcomes, instant=NOW)[0]
        self.assertEqual(phrases, [terms(everything[0])])
        reserved = {terms(everything[0])}
        self.assertEqual(plan_phrases(ABROAD, history, reserved, expand=True, limit=24, outcomes=outcomes,
                                      instant=NOW)[0], [])
        # While unsearched phrases remain, refresh does not displace them.
        fresh = plan_phrases(ABROAD, {terms(everything[0]): 0}, set(), expand=True, limit=24, outcomes=outcomes[:1],
                             instant=NOW)[0]
        self.assertEqual(len(fresh), 24)
        self.assertNotIn(terms(everything[0]), {terms(phrase) for phrase in fresh})


class AbroadRelevanceTests(unittest.TestCase):
    def test_title_naming_a_destination_matches_abroad_keywords(self):
        from parser_targets import TargetCriteria, assess
        target = TargetCriteria.model_validate(ABROAD["target"])
        filters = {"kinds": ["group", "supergroup"]}
        verdict = lambda title: assess({"title": title, "username": "x", "kind": "group"}, target, filters)[0]
        self.assertEqual(verdict("Работа в Германии | вакансии"), "candidate")
        self.assertEqual(verdict("Вахта в Польше"), "candidate")
        for title in ("Работа в России", "Работа в Москве", "Вахта в Израиле", "Котики в Польше"):
            self.assertEqual(verdict(title), "irrelevant", title)
        # Most of this preset's phrases are about work abroad, so "вахта" alone confirms nothing.
        mostly = TargetCriteria.model_validate({"keywords": ["работа за границей", "вахта за рубежом", "вакансии в Европе",
                                                             "вахта", "чат вакансий"]})
        row = {"username": "x", "kind": "supergroup", "public_access": True, "rights": {"text": True}}
        check = lambda target, title, text="": assess({**row, "title": title, "description": text}, target, filters, checked=True)
        self.assertEqual(check(mostly, "Вахта Сургут"), ("review", "target_abroad_unconfirmed"))
        for title, text in (("Вахта в Польше", ""), ("Вахта", "Работа в Европе с жильём"), ("Вахта за рубежом", "")):
            self.assertEqual(check(mostly, title, text)[0], "confirmed", title)
        # Presets that mention abroad only among other topics are not narrowed.
        mixed = TargetCriteria.model_validate({"keywords": ["работа за границей", "вахта", "работа москва", "работа минск",
                                                            "чат вакансий"]})
        self.assertEqual(check(mixed, "Вахта Сургут")[0], "confirmed")
        # A preset with its own countries keeps its exact geography rules.
        own = TargetCriteria.model_validate({**ABROAD["target"], "countries": ["Польша"]})
        self.assertEqual(assess({"title": "Работа в Германии", "username": "x", "kind": "group"}, own, filters)[0],
                         "irrelevant")


if __name__ == "__main__":
    unittest.main()

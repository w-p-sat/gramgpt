"""Офлайн-тести генерації нативних пошукових фраз Parser V3 (без звернень до Telegram)."""
import unittest

from parser_geography import infer_country, mentioned_countries
from parser_native_plan import plan_phrases, predicted_yield, word_scores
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


if __name__ == "__main__":
    unittest.main()

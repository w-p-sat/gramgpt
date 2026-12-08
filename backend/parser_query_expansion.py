from itertools import chain, pairwise
from functools import lru_cache

from parser_geography import country_key, infer_country
from parser_targets import has_term, terms


# Discovery vocabulary only. The preset still supplies all verification criteria.
ALIASES = (
    ("работа", "вакансии", "трудоустройство"),
    ("робота", "вакансії", "працевлаштування"),
    ("job search", "jobs", "job vacancies", "employment"),
    ("вахта", "вахтовая работа", "работа вахтой"),
    ("водій", "далекобійник"),
    ("водитель", "дальнобойщик"),
    ("software developer", "software engineer", "programmer"),
    ("польща", "poland", "polska", "польша"),
    ("німеччина", "germany", "deutschland", "германия"),
    ("україна", "ukraine", "украина"),
    ("россия", "россии"),
    ("беларусь", "беларуси"),
    ("київ", "kyiv", "киев"),
    ("варшава", "warsaw", "warszawa"),
)
COUNTRY_CITIES = {
    "польща": ("Варшава", "Краків", "Вроцлав"),
    "німеччина": ("Берлін", "Гамбург", "Мюнхен"),
    "україна": ("Київ", "Львів", "Одеса"),
    "россия": ("Москва", "Санкт-Петербург", "Казань"),
    "беларусь": ("Минск", "Гомель", "Брест"),
}
ALIAS_BY_TERM = {word: group for group in ALIASES for word in group}


def aliases(phrase):
    normalized = terms(phrase)
    for word, group in ALIAS_BY_TERM.items():
        if has_term(normalized, word):
            for alternative in group:
                if alternative != word:
                    yield f" {normalized} ".replace(f" {word} ", f" {alternative} ", 1).strip()


def unique_phrases(values):
    seen = set()
    for value in values:
        key = terms(value)
        if key and key not in seen:
            seen.add(key)
            yield value


@lru_cache(maxsize=64)
def country_suffixes(countries):
    return tuple(sorted(((terms(country), country_key(country)) for country in countries),
                        key=lambda pair: -len(pair[0])))


def redundant_country_suffix(query, countries):
    key = terms(query)
    if key.startswith("site t me "):
        key = key.removeprefix("site t me ")
    names = country_suffixes(tuple(countries))
    for suffix, code in names:
        if not suffix or not key.endswith(" " + suffix):
            continue
        prefix = key[:-(len(suffix) + 1)]
        if infer_country(prefix) == code or any(
            candidate == code and has_term(prefix, name) for name, candidate in names
        ):
            return True
    return False


def variants(query, target):
    subject = query.removeprefix("site:t.me ")
    key = terms(subject)
    markers = {"ru": ("чат", "группа"), "uk": ("чат", "група"), "en": ("group chat", "community"),
               "be": ("чат", "суполка"), "pl": ("czat", "grupa")}
    group_terms = chain.from_iterable(markers.get(language, ()) for language in target.languages or ["uk", "en"])
    yield from (f"{subject} {word}" for word in group_terms if not has_term(key, word))
    yield from aliases(subject)

    mentioned_countries = tuple(country for country in COUNTRY_CITIES if any(
        has_term(key, form) for form in ALIAS_BY_TERM.get(country, (country,))))
    countries = target.countries or mentioned_countries
    cities = target.cities or tuple(chain.from_iterable(
        COUNTRY_CITIES.get(ALIAS_BY_TERM.get(terms(country), (terms(country),))[0], ()) for country in countries
    ))
    dimensions = [tuple(unique_phrases(chain(values, chain.from_iterable(map(aliases, values)))))
                  for values in (countries, cities, target.professions)]
    for qualifier in chain.from_iterable(dimensions):
        if not has_term(key, qualifier):
            yield f"{subject} {qualifier}"
    # Pair dimensions in preset order to keep the expansion finite even for large presets.
    for first, second in pairwise(values for values in dimensions if values):
        for left, right in zip(first, second):
            addition = " ".join(word for word in (left, right) if not has_term(key, word))
            if addition:
                yield f"{subject} {addition}"
    for topic, words in target.categories.items():
        if any(has_term(key, word) for word in words) and not has_term(key, topic):
            yield f"{subject} {topic}"

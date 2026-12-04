from itertools import chain, pairwise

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


def variants(query, target):
    subject = query.removeprefix("site:t.me ")
    key = terms(subject)
    markers = {"ru": ("чат", "группа"), "uk": ("чат", "група"), "en": ("group chat", "community")}
    group_terms = chain.from_iterable(markers.get(language, ()) for language in target.languages or ["uk", "en"])
    yield from (f"{subject} {word}" for word in group_terms if not has_term(key, word))
    yield from aliases(subject)

    mentioned_countries = tuple(country for country in COUNTRY_CITIES if any(
        has_term(key, form) for form in ALIAS_BY_TERM.get(country, (country,))))
    countries = mentioned_countries or target.countries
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

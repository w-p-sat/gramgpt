from itertools import chain, pairwise
from functools import lru_cache

from parser_geography import (
    ABROAD_MARKERS, DESTINATIONS, EUROPE, MARKER_LANGUAGE, POLISH_CITIES, abroad_markers, abroad_origins, country_key,
    infer_country, mentioned_countries as places_in,
)
from parser_targets import has_term, russian_phrase, terms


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
# Case forms of one name, not synonyms: swapping them breaks grammar ("для граждан россия").
CASE_FORMS = {("россия", "россии"), ("беларусь", "беларуси")}
# Telegram contacts search needs every word in a group title; titles are short.
# Measured on preset history: 1-3 words return 1.5-7 groups per phrase, 4 words 0.5, 5 words 0.04.
# Prepositions and conjunctions are not counted: "работа за границей" returns as much as a two-word phrase.
MAX_GENERATED_WORDS = 3
FUNCTION_WORDS = frozenset(
    "в во на за с со о об по для и из к у от до без при про через под над "
    "з із зі та й від під між "
    "w we z ze na do dla od po przy bez "
    "in on at for of to the and a an with from".split()
)


def content_words(key):
    """Words of a normalized phrase that narrow a title search."""
    return [word for word in key.split() if word not in FUNCTION_WORDS]


def _city_names(block):
    """Polish and first Cyrillic (Ukrainian nominative) name of each listed city."""
    for line in block.strip().splitlines():
        words = line.split()
        cyrillic = next((word for word in words if any("а" <= char.lower() <= "я" or char in "іїєґ" for char in word)), None)
        yield from (word.replace("_", " ") for word in (words[0], cyrillic) if word)


# Fallback cities when a preset names a country but no cities.
FALLBACK_CITIES = {"PL": tuple(dict.fromkeys(_city_names(POLISH_CITIES)))}


def aliases(phrase):
    """Synonym swaps. A non-place word is swapped only at the start of the phrase: inside it an
    adjective agrees with the original noun ("сезонные вакансии" must not become "сезонные работа")."""
    normalized = terms(phrase)
    for word, group in ALIAS_BY_TERM.items():
        if group in CASE_FORMS:
            continue
        if has_term(normalized, word) and (places_in(word) or f"{normalized} ".startswith(f"{word} ")):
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


def destination_variants(subject, target):
    """"работа за границей" -> "работа в Польше", "работа в Германии"...: titles name the country.
    Only for presets without their own countries; origins such as "для граждан России" are skipped."""
    key = terms(subject)
    if target.countries:
        return
    vocabulary = (*target.keywords, *(word for words in target.categories.values() for word in words))
    origins = abroad_origins(tuple(vocabulary))
    for marker in abroad_markers((key,)):
        forms = DESTINATIONS[MARKER_LANGUAGE.get(marker, "ru")]
        for code, place in forms.items():
            if code in origins or ABROAD_MARKERS[marker] and code not in EUROPE:
                continue
            yield f" {key} ".replace(f" {marker} ", f" {terms(place)} ", 1).strip()


def script(text):
    """"cyrillic", "latin", "mixed" or None: Telegram titles rarely mix alphabets within one phrase."""
    kinds = {"cyrillic" if "\u0400" <= char <= "\u04ff" else "latin" for char in text if char.isalpha()}
    return (kinds.pop() if len(kinds) == 1 else "mixed") if kinds else None


def variants(query, target):
    """Expansions of one seed. An addition in another alphabet is left out ("Praca dla Ukraińców Сопот",
    "з Польщі в Німеччину community"), except a Latin place name, common in Cyrillic titles ("українці Warszawa")."""
    subject = query.removeprefix("site:t.me ")
    own = script(subject)
    seed = set(terms(subject).split())
    for phrase in _variants(subject, target):
        added = " ".join(word for word in terms(phrase).split() if word not in seed)
        kind = script(added)
        if own == "mixed" or kind in (None, own, "mixed") or own == "cyrillic" and places_in(added):
            yield phrase


def _variants(subject, target):
    key = terms(subject)
    yield from destination_variants(subject, target)
    markers = {"ru": ("чат", "группа"), "uk": ("чат", "група"), "en": ("group chat", "community"),
               "be": ("чат", "суполка"), "pl": ("czat", "grupa")}
    group_terms = chain.from_iterable(markers.get(language, ()) for language in target.languages or ["uk", "en"])
    yield from (f"{subject} {word}" for word in group_terms if not has_term(key, word))
    yield from aliases(subject)

    mentioned_countries = tuple(country for country in COUNTRY_CITIES if any(
        has_term(key, form) for form in ALIAS_BY_TERM.get(country, (country,))))
    countries = target.countries or mentioned_countries
    cities = target.cities or tuple(dict.fromkeys(chain.from_iterable(
        FALLBACK_CITIES.get(country_key(country))
        or COUNTRY_CITIES.get(ALIAS_BY_TERM.get(terms(country), (terms(country),))[0], ()) for country in countries
    )))
    # A seed that already names a place (in any case form) gets no further geography.
    if places_in(key):
        countries = cities = ()
    dimensions = [tuple(unique_phrases(chain(values, chain.from_iterable(map(aliases, values)))))
                  for values in (countries, cities, target.professions)]
    # Cities first: they split one broad country search into many distinct result sets.
    for qualifier in chain(dimensions[1], dimensions[0], dimensions[2]):
        if not has_term(key, qualifier):
            yield f"{subject} {qualifier}"
    # Pair dimensions in preset order to keep the expansion finite even for large presets.
    for first, second in pairwise(values for values in dimensions if values):
        for left, right in zip(first, second):
            addition = " ".join(word for word in (left, right) if not has_term(key, word))
            if addition:
                yield f"{subject} {addition}"
    stems = set(russian_phrase(key).split())
    for topic, words in target.categories.items():
        # A category name that repeats the phrase's own words ("для русскоязычных Русскоязычные") adds nothing.
        if any(has_term(key, word) for word in words) and not has_term(key, topic) \
                and not set(russian_phrase(terms(topic)).split()) <= stems:
            yield f"{subject} {topic}"

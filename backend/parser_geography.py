import re
import unicodedata
from functools import lru_cache


COUNTRY_NAMES = {
    "PL": "Poland Polska Polski Polsce Polskę Polską Польща Польщі Польщу Польщею Польша Польше Польшу Польши Польшей Польшча Польшчы Польшчу Polsha Polshcha Polshchi Polshchy",
    "UA": "Україна Україні Україну Украина Украине Ukraine Ukraina",
    "BY": "Білорусь Білорусі Беларусь Беларусі Белоруссия Беларуси Belarus Bialorus Białoruś",
    "DE": "Німеччина Німеччині Германия Германии Germany Deutschland Niemcy Niemczech",
    "CH": "Швейцарія Швейцарії Швейцария Швейцарии Switzerland Schweiz",
    "NO": "Норвегія Норвегії Норвегия Норвегии Norway Norge",
    "NL": "Нідерланди Нідерландах Нидерланды Нидерландах Netherlands Nederland",
    "CZ": "Чехія Чехії Чехия Чехии Czechia Česko",
    "LT": "Литва Литві Литве Lithuania Lietuva",
    "GB": "Британія Британії Великобританія Великобритания UK",
    "US": "США|United States|United States of America",
    "CA": "Канада Канаді Канаде Canada",
    "FR": "Франція Франції Франция Франции France",
    "IT": "Італія Італії Италия Италии Italy Italia",
    "ES": "Іспанія Іспанії Испания Испании Spain España",
    "RU": "Росія Росії Росію Россия России Россию Расія Расіі Russia Rossiya Rosiya",
    "KZ": "Казахстан Казахстані Казахстане Қазақстан Kazakhstan Qazaqstan",
    "TH": "Таїланд Таїланді Таиланд Таиланде Тайланд Тайланде Thailand",
}

POLISH_CITIES = """
Warszawa Warsaw Варшава Варшаві Варшаве Варшавы Варшаву Варшава Varshava Varšava
Wrocław Wroclaw Вроцлав Вроцлаві Вроцлаве Уроцлаў Вроцлаў Vrotslav Vroclav Wroclav Breslau
Kraków Krakow Cracow Краків Кракові Краков Кракове Кракаў Krakiv Krakov
Poznań Познань Познані Познани
Gdańsk Гданськ Гданську Гданьск Гданьске Hdansk Danzig
Łódź Лодзь Лодзі Лодзи Lodzh
Katowice Катовіце Катовице Катавіцэ Katovitse Katovice
Lublin Люблін Любліні Люблин Люблине Liublin Lyublin
Szczecin Щецин Щецині Щецине Шчэцін Shchetsin Shchecin Stettin
Bydgoszcz Бидгощ Бидгощі Быдгощ Быдгоще Быдгашч Bydgosch Bidgoshch
Rzeszów Rzeszow Жешув Жешуві Жешуве Жэшаў Zheshuv Rzeshuv
Opole Ополе Ополі Аполе
Białystok Bialystok Білосток Білостоці Белосток Белостоке Беласток Bilostok Belostok Belastok
Toruń Torun Торунь Торуні Торуне Torun
Gdynia Гдиня Гдині Гдыня Гдыне Gdynya Hdynia
Zielona_Góra Zielona_Gora Зелена_Гура Зелёна_Гура Зелена_Гора Zelena_Gura
Legnica Легніца Легница Легніцы Legnitsa
Wałbrzych Walbrzych Валбжих Валбжиху Валбжых Valbzhikh
Kalisz Каліш Калиш Kalish
Częstochowa Czestochowa Ченстохова Ченстохові Чэнстахова Chenstokhova
Radom Радом Радомі Радоме
Kielce Кельце Кельцах Кельцы Keltse
Olsztyn Ольштин Ольштині Альштын Olshtyn
Przemyśl Przemysl Перемишль Перемишлі Пшемысль Пшэмысль Peremyshl
Sopot Сопот Сопоті Сопоте
Gliwice Глівіце Гливице Глівіцэ Glivice
Tarnów Tarnow Тарнув Тарнуві Тарнаў Tarnuv
"""

_LATIN = str.maketrans({"ł": "l"})


@lru_cache(maxsize=8192)
def geographic_text(value):
    value = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", value or "")
    value = unicodedata.normalize("NFC", value).casefold().translate(_LATIN)
    # Keep Cyrillic letters intact while accepting Polish names without diacritics.
    value = re.sub(r"[a-z\u00c0-\u024f]+", lambda match: "".join(
        char for char in unicodedata.normalize("NFKD", match[0]) if not unicodedata.combining(char)
    ), value)
    return " ".join(re.findall(r"[^\W_]+", value))


_COUNTRIES = {
    geographic_text(alias): code
    for code, names in COUNTRY_NAMES.items()
    for alias in (names.split("|") if "|" in names else names.split())
}
_COUNTRIES.update({"united kingdom": "GB", "great britain": "GB"})
_PL_CITIES = {geographic_text(word) for word in POLISH_CITIES.split()}


def country_key(value):
    """Canonical code for recognized names, retaining custom criteria for comparison."""
    key = geographic_text(value)
    if not key:
        return None
    if len(key) == 2 and key.isascii() and key.isalpha():
        return key.upper()
    return _COUNTRIES.get(key, key)


@lru_cache(maxsize=8192)
def mentioned_countries(*fields):
    text = " " + geographic_text(" ".join(field or "" for field in fields)) + " "
    countries = {code for alias, code in _COUNTRIES.items() if f" {alias} " in text}
    if any(f" {city} " in text for city in _PL_CITIES):
        countries.add("PL")
    return frozenset(countries)


def infer_country(*fields):
    countries = mentioned_countries(*fields)
    return next(iter(countries)) if len(countries) == 1 else None


DIASPORA = {
    "UA": ("українці", "украинцы", "украінцы", "ukrainians", "ukraińcy"),
    "BY": ("білоруси", "белорусы", "беларусы", "belarusians", "białorusini"),
}
_DIASPORA = {code: "|".join(geographic_text(word) for word in words) for code, words in DIASPORA.items()}


def diaspora_destination(title):
    """Resolve an explicit community-and-location phrase in a group title."""
    text = geographic_text(title)
    if not text:
        return None
    names = {**_COUNTRIES, **dict.fromkeys(_PL_CITIES, "PL")}
    places = {code for name, code in names.items() if f" {name} " in f" {text} "}
    origins = {code for code, words in _DIASPORA.items()
               if re.search(rf"(?:^| )(?:{words})(?: |$)", text)}
    for words in _DIASPORA.values():
        matched = re.search(rf"(?:^| )(?:{words}) (?:у|в|ў|in|w|we) (.+)$", text)
        if matched:
            destinations = {code for name, code in names.items()
                            if f" {matched[1]} ".startswith(f" {name} ")}
            if len(destinations) == 1 and not places.difference(origins | destinations):
                return next(iter(destinations))
    return None


def group_country(row, configured=()):
    saved = country_key(row.get("country"))
    if saved:
        return saved
    fields = (row.get("title"), row.get("description"), row.get("username"))
    inferred = infer_country(*fields) or diaspora_destination(fields[0])
    if inferred or not configured:
        return inferred
    names = [(geographic_text(name), country_key(name)) for name in configured]
    custom_names = [(name, code) for name, code in names if len(name) > 2 and name not in _COUNTRIES]
    if not custom_names:
        return None
    text = f" {geographic_text(' '.join(field or '' for field in fields))} "
    # A configured country outside the known vocabulary can still be supported
    # by its full name in this group's own metadata, with ambiguous cases held.
    recognized = any(f" {name} " in text for name in (*_COUNTRIES, *_PL_CITIES))
    if recognized:
        return None
    custom = {code for name, code in custom_names if f" {name} " in text}
    return next(iter(custom)) if len(custom) == 1 else None

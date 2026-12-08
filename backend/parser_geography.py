import re
import unicodedata


COUNTRY_NAMES = {
    "PL": "Poland Polska Polski Polsce Polskę Polską Польща Польщі Польщу Польша Польше Польшу Польшча Польшчы Польшчу Polsha Polshcha Polshchi Polshchy",
    "UA": "Україна Україні Україну Украина Украине Ukraine Ukraina",
    "BY": "Білорусь Білорусі Беларусь Беларусі Белоруссия Беларуси Belarus Bialorus Białoruś",
    "DE": "Німеччина Німеччині Германия Германии Germany Deutschland",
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


def infer_country(*fields):
    text = " " + geographic_text(" ".join(field or "" for field in fields)) + " "
    countries = {code for alias, code in _COUNTRIES.items() if f" {alias} " in text}
    if any(f" {city} " in text for city in _PL_CITIES):
        countries.add("PL")
    return next(iter(countries)) if len(countries) == 1 else None


def group_country(row):
    return country_key(row.get("country")) or infer_country(
        row.get("title"), row.get("description"), row.get("username"),
    )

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
    "GE": "Грузія Грузії Грузия Грузии Georgia Sakartvelo",
    "IL": "Ізраїль Ізраїлі Израиль Израиле Israel",
    "VN": "В'єтнам В’єтнам Вʼєтнам Вьетнам Вьетнаме Vietnam",
    "ID": "Індонезія Індонезії Индонезия Индонезии Indonesia",
    "RS": "Сербія Сербії Сербия Сербии Serbia Srbija",
    "TR": "Туреччина Туреччині Турция Турции Turkey Türkiye",
    "AE": "ОАЕ ОАЭ Емірати Эмираты UAE",
    "CY": "Кіпр Кіпрі Кипр Кипре Cyprus",
    "ME": "Чорногорія Чорногорії Черногория Черногории Montenegro",
    "BG": "Болгарія Болгарії Болгария Болгарии Bulgaria",
    "PT": "Португалія Португалії Португалия Португалии Portugal",
    "LV": "Латвія Латвії Латвия Латвии Latvia Latvija",
    "EE": "Естонія Естонії Эстония Эстонии Estonia Eesti",
    "MD": "Молдова Молдові Молдове Молдавия Moldova",
    "AM": "Вірменія Вірменії Армения Армении Armenia",
    "AZ": "Азербайджан Азербайджані Азербайджане Azerbaijan",
    "AT": "Австрія Австрії Австрия Австрии Austria Österreich",
    "SK": "Словаччина Словаччині Словакия Словакии Slovakia Slovensko",
    "SE": "Швеція Швеції Швеция Швеции Sweden Sverige",
    "FI": "Фінляндія Фінляндії Финляндия Финляндии Finland Suomi",
    "IE": "Ірландія Ірландії Ирландия Ирландии Ireland",
    "BE": "Бельгія Бельгії Бельгия Бельгии Belgium",
    "GR": "Греція Греції Греция Греции Greece",
    "UZ": "Узбекистан Узбекистані Узбекистане Uzbekistan",
    "KG": "Киргизстан Кыргызстан Киргизия Kyrgyzstan",
}

POLISH_CITIES = """
Warszawa Warsaw Варшава Варшаві Варшаве Варшавы Варшаву Варшава Varshava Varšava
Wrocław Wroclaw Вроцлав Вроцлаві Вроцлаве Уроцлаў Вроцлаў Vrotslav Vroclav Wroclav Breslau
Kraków Krakow Cracow Краків Кракові Краков Кракове Кракаў Krakiv Krakov
Poznań Познань Познані Познани
Gdańsk Гданськ Гданську Гданьськ Гданьську Гданьск Гданьске Hdansk Danzig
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
_PL_CITIES = {geographic_text(word.replace("_", " ")) for word in POLISH_CITIES.split()}

# Major cities of other countries. They decide a group's country only when its metadata
# names no country and no Polish city, so existing classifications never change.
WORLD_CITIES = {
    "UA": "Київ Киев Kyiv Kiev Харків Харьков Kharkiv Одеса Одесса Odesa Odessa Львів Львов Lviv Дніпро Днепр Dnipro "
          "Запоріжжя Запорожье Вінниця Винница Полтава Чернігів Чернигов Житомир Рівне Тернопіль Тернополь "
          "Луцьк Луцк Ужгород Чернівці Черновцы Миколаїв Николаев Херсон Кропивницький Черкаси Черкассы",
    "BY": "Мінськ Минск Minsk Гомель Брест Гродно Гродна Вітебськ Витебск Віцебск Могилев Магілёў Бобруйск",
    "RU": "Москва Москве Москвы Moscow Петербург СПб Питер Новосибирск Екатеринбург Казань Самара Омск Челябинск "
          "Ростов Уфа Красноярск Пермь Воронеж Волгоград Краснодар Саратов Тюмень Ижевск Барнаул Иркутск "
          "Ярославль Калининград Сочи Тула Курск Энгельс Липецк Пенза Рязань Хабаровск Владивосток Ставрополь "
          "Махачкала Томск Оренбург Кемерово Набережные_Челны Нижний_Новгород",
    "GE": "Тбілісі Тбилиси Tbilisi Батумі Батуми Batumi Кутаїсі Кутаиси",
    "IL": "Тель-Авів Тель-Авив Хайфа Ашдод Нетанья Ришон Иерусалим Єрусалим",
    "VN": "Нячанг Nha_Trang Дананг Danang Хошимін Хошимин Ханой Hanoi Фукуок",
    "TH": "Пхукет Phuket Паттайя Pattaya Бангкок Bangkok Самуи Чиангмай",
    "ID": "Балі Bali Джакарта",
    "RS": "Белград Београд Belgrade Нови_Сад Novi_Sad",
    "TR": "Стамбул Istanbul Анталья Анталия Antalya Аланья Алания Alanya Анкара Измир Мерсин",
    "AE": "Дубай Дубаї Dubai Абу-Дабі Абу-Даби Шарджа",
    "KZ": "Алмати Алматы Almaty Астана Astana Шымкент Караганда",
    "DE": "Берлін Берлин Berlin Мюнхен München Munich Гамбург Hamburg Франкфурт Кельн Дюссельдорф",
    "CZ": "Прага Praha Prague Брно Brno Острава",
    "LT": "Вільнюс Вильнюс Vilnius Каунас Kaunas Клайпеда",
    "LV": "Рига Rīga Riga Даугавпилс",
    "EE": "Таллін Таллин Tallinn Тарту",
    "MD": "Кишинів Кишинев Chișinău Chisinau Тирасполь",
    "AM": "Єреван Ереван Yerevan",
    "AZ": "Баку Baku",
    "CY": "Лімасол Лимассол Limassol Ларнака Пафос",
    "ME": "Будва Budva Подгорица Тиват",
    "BG": "Софія София Sofia Варна Varna Бургас",
    "PT": "Лісабон Лиссабон Lisbon Порту",
    "ES": "Мадрид Барселона Barcelona Валенсія Валенсия Аликанте Малага",
    "IT": "Рим Мілан Милан Milano Неаполь",
    "FR": "Париж Paris Ліон Лион Марсель Ницца",
    "GB": "Лондон London Манчестер",
    "US": "Нью-Йорк Нью-Йорку Чикаго Майами Лос-Анджелес",
    "CA": "Торонто Toronto Ванкувер Монреаль",
    "NL": "Амстердам Amsterdam Роттердам",
    "AT": "Відень Вена Wien Vienna",
    "SK": "Братислава Bratislava Кошице",
    "UZ": "Ташкент Tashkent Самарканд",
    "KG": "Бішкек Бишкек Bishkek",
}
_WORLD_CITIES = {geographic_text(word.replace("_", " ")): code for code, words in WORLD_CITIES.items()
                 for word in words.split()}
# Case endings of Ukrainian, Russian, Belarusian and Polish place names ("Гданську", "Wrocławiu").
_ENDINGS = {"", "а", "я", "у", "ю", "і", "и", "е", "ы", "ом", "ем", "ой", "ою", "ей", "ові", "ах",
            "a", "u", "i", "e", "y", "ie", "iu", "em", "iem", "ia", "ach"}


# Names that are also common words when inflected ("рівні" = equal).
_EXACT_ONLY = {"рівне", "вена", "казань", "рим", "порту"}


def _stems(names):
    stems = {}
    for name, code in names.items():
        if " " in name or "-" in name or name in _EXACT_ONLY:
            continue
        stem = name[:-1] if name[-1] in "аяоеиыуюіїьйaeiouy" else name
        for value in (stem, name[:-2] + "ов" if name.endswith("ів") else None):
            if value and len(value) >= 4:
                stems.setdefault(value, code)
    return stems


_PL_STEMS = _stems(dict.fromkeys(_PL_CITIES, "PL"))
_WORLD_STEMS = _stems(_WORLD_CITIES)


def _inflected(token, stems):
    for cut in range(0, 4):
        stem = token[:len(token) - cut] if cut else token
        if stem in stems and token[len(stem):] in _ENDINGS:
            return stems[stem]
    return None


def country_key(value):
    """Canonical code for recognized names, retaining custom criteria for comparison."""
    key = geographic_text(value)
    if not key:
        return None
    if len(key) == 2 and key.isascii() and key.isalpha():
        return key.upper()
    return _COUNTRIES.get(key, key)


def _split_names(names):
    single = {name: code for name, code in names.items() if " " not in name}
    multi = {name: code for name, code in names.items() if " " in name}
    return single, multi


_COUNTRY_WORDS, _COUNTRY_PHRASES = _split_names(_COUNTRIES)
_PL_WORDS, _PL_PHRASES = _split_names(dict.fromkeys(_PL_CITIES, "PL"))
_WORLD_WORDS, _WORLD_PHRASES = _split_names(_WORLD_CITIES)


@lru_cache(maxsize=16384)
def mentioned_countries(*fields):
    text = " " + geographic_text(" ".join(field or "" for field in fields)) + " "
    tokens = text.split()
    countries = {_COUNTRY_WORDS[token] for token in tokens if token in _COUNTRY_WORDS}
    countries.update(code for name, code in _COUNTRY_PHRASES.items() if f" {name} " in text)
    if (any(token in _PL_WORDS or _inflected(token, _PL_STEMS) for token in tokens)
            or any(f" {name} " in text for name in _PL_PHRASES)):
        countries.add("PL")
    if countries:
        return frozenset(countries)
    # Weaker evidence: a city of another country, used only when nothing above matched.
    cities = {code for name, code in _WORLD_PHRASES.items() if f" {name} " in text}
    cities.update(code for token in tokens if (code := _WORLD_WORDS.get(token) or _inflected(token, _WORLD_STEMS)))
    return frozenset(cities)


def infer_country(*fields):
    countries = mentioned_countries(*fields)
    return next(iter(countries)) if len(countries) == 1 else None


# "Abroad" wording in a preset's vocabulary. Telegram group titles name the country instead
# ("Работа в Польше"), so such a preset searches each destination and accepts groups found there.
# The value marks wording limited to Europe.
ABROAD_MARKERS = {
    "за границей": False, "за рубежом": False, "за кордоном": False, "abroad": False,
    "в европе": True, "в евросоюзе": True, "в європі": True, "у європі": True, "in europe": True,
}
MARKER_LANGUAGE = {"за кордоном": "uk", "в європі": "uk", "у європі": "uk", "abroad": "en", "in europe": "en"}
EUROPE = frozenset("PL DE CZ LT LV EE FI NL BE FR IT ES PT NO SE SK AT CH IE GR BG RS ME CY".split())
# Locative forms per language; each is recognised by mentioned_countries.
DESTINATIONS = {
    "ru": {"PL": "в Польше", "DE": "в Германии", "CZ": "в Чехии", "LT": "в Литве", "LV": "в Латвии",
           "EE": "в Эстонии", "FI": "в Финляндии", "NL": "в Нидерландах", "BE": "в Бельгии", "FR": "во Франции",
           "IT": "в Италии", "ES": "в Испании", "PT": "в Португалии", "NO": "в Норвегии", "SE": "в Швеции",
           "SK": "в Словакии", "AT": "в Австрии", "CH": "в Швейцарии", "IE": "в Ирландии", "GR": "в Греции",
           "BG": "в Болгарии", "RS": "в Сербии", "ME": "в Черногории", "CY": "на Кипре", "IL": "в Израиле",
           "TR": "в Турции", "AE": "в ОАЭ", "GE": "в Грузии", "AM": "в Армении", "KZ": "в Казахстане",
           "US": "в США", "CA": "в Канаде"},
    "uk": {"PL": "у Польщі", "DE": "у Німеччині", "CZ": "у Чехії", "LT": "у Литві", "LV": "у Латвії",
           "EE": "в Естонії", "FI": "у Фінляндії", "NL": "у Нідерландах", "BE": "у Бельгії", "FR": "у Франції",
           "IT": "в Італії", "ES": "в Іспанії", "PT": "у Португалії", "NO": "у Норвегії", "SE": "у Швеції",
           "SK": "у Словаччині", "AT": "в Австрії", "CH": "у Швейцарії", "IE": "в Ірландії", "GR": "у Греції",
           "BG": "у Болгарії", "RS": "у Сербії", "ME": "у Чорногорії", "CY": "на Кіпрі", "IL": "в Ізраїлі",
           "TR": "у Туреччині", "AE": "в ОАЕ", "GE": "у Грузії", "AM": "у Вірменії", "KZ": "у Казахстані",
           "US": "у США", "CA": "у Канаді"},
    "en": {"PL": "in Poland", "DE": "in Germany", "CZ": "in Czechia", "LT": "in Lithuania", "LV": "in Latvia",
           "EE": "in Estonia", "FI": "in Finland", "NL": "in Netherlands", "BE": "in Belgium", "FR": "in France",
           "IT": "in Italy", "ES": "in Spain", "PT": "in Portugal", "NO": "in Norway", "SE": "in Sweden",
           "SK": "in Slovakia", "AT": "in Austria", "CH": "in Switzerland", "IE": "in Ireland", "GR": "in Greece",
           "BG": "in Bulgaria", "RS": "in Serbia", "ME": "in Montenegro", "CY": "in Cyprus", "IL": "in Israel",
           "TR": "in Turkey", "AE": "in UAE", "GE": "in Georgia", "AM": "in Armenia", "KZ": "in Kazakhstan",
           "CA": "in Canada"},
}
_DESTINATION_TEXT = tuple((code, geographic_text(phrase)) for forms in DESTINATIONS.values()
                          for code, phrase in forms.items())


@lru_cache(maxsize=256)
def abroad_origins(vocabulary):
    """Countries a preset names other than as a destination ("для граждан России"): never treated as abroad."""
    text = " ".join(vocabulary)
    padded = f" {geographic_text(text)} "
    stated = {code for code, phrase in _DESTINATION_TEXT if f" {phrase} " in padded}
    return frozenset(mentioned_countries(text) - stated)


def abroad_markers(vocabulary):
    padded = f" {geographic_text(' '.join(vocabulary))} "
    return tuple(marker for marker in ABROAD_MARKERS if f" {marker} " in padded)


_ABROAD_WORDS = re.compile(r"\b(?:за границ\w*|за рубеж\w*|зарубеж\w*|за кордон\w*|закордон\w*|международн\w*|"
                           r"европ\w*|європ\w*|евросоюз\w*|євросоюз\w*|ес|єс|шенген\w*|abroad|overseas|europe\w*|eu)\b")


@lru_cache(maxsize=256)
def abroad_required(vocabulary):
    """A vocabulary that is mostly about work abroad: at least a third of its phrases say so.
    Presets that only list a few such phrases among others are not narrowed."""
    stated = sum(bool(_ABROAD_WORDS.search(geographic_text(phrase))) for phrase in vocabulary)
    return bool(stated) and stated * 3 >= len(vocabulary)


def abroad_evidence(text, origins=frozenset()):
    return bool(_ABROAD_WORDS.search(geographic_text(text)) or set(mentioned_countries(text)) - origins)


def destination_mentions(text, origins=frozenset()):
    """(code, phrase) for each destination named in a normalized title, such as ("DE", "в германии")."""
    padded = f" {text} "
    return [(code, phrase) for code, phrase in _DESTINATION_TEXT if code not in origins and f" {phrase} " in padded]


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

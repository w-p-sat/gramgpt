import re
import unicodedata
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import BaseModel, Field
from snowballstemmer import stemmer
from parser_geography import (
    ABROAD_MARKERS, EUROPE, abroad_evidence, abroad_markers, abroad_origins, abroad_required, country_key,
    destination_mentions, group_country,
)


Term = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\w")]
TARGET_GROUPS = {"confirmed", "manual_access"}


class TargetCriteria(BaseModel):
    categories: dict[Term, Annotated[list[Term], Field(min_length=1, max_length=60)]] = Field(default_factory=dict, max_length=50)
    keywords: list[Term] = Field(default_factory=list)
    stop_words: list[Term] = Field(default_factory=list, max_length=150)
    languages: list[Term] = Field(default_factory=list, max_length=30)
    countries: list[Term] = Field(default_factory=list, max_length=60)
    cities: list[Term] = Field(default_factory=list, max_length=60)
    professions: list[Term] = Field(default_factory=list, max_length=60)
    minimum_matches: int = Field(1, ge=1, le=20)
    rights: list[Literal["text", "photo", "video", "document", "link_previews"]] = Field(default_factory=list, max_length=5)
    account_rights: bool = False
    verify_writing: bool = False
    telegram_search: Literal["contacts", "global", "disabled"] = "contacts"
    catalog_search: bool = False
    providers: dict[Literal["exa", "serper", "tavily", "wikimedia", "commoncrawl", "telediscover"], int] = Field(
        default_factory=dict, max_length=6,
    )
    minutes: int = Field(60, ge=15, le=43200)


@lru_cache(maxsize=16384)
def terms(value):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value or "").casefold()))


@lru_cache(maxsize=16384)
def _padded_terms(phrase):
    keyword = terms(phrase)
    return f" {keyword} " if keyword else ""


@lru_cache(maxsize=512)
def _padded_words(words):
    """(" term ", "term") for each phrase, computed once per word list instead of per group."""
    return tuple((_padded_terms(word), terms(word)) for word in words)


def has_term(text, phrase):
    keyword = _padded_terms(phrase)
    return bool(keyword and keyword in f" {text} ")


@lru_cache(maxsize=4096)
def russian_stem(word):
    return stemmer("russian").stemWord(word) if re.fullmatch(r"[а-яё]+", word) else word


def russian_phrase(text):
    return " ".join(map(russian_stem, text.split()))


@lru_cache(maxsize=256)
def _abroad(required):
    return abroad_markers(required), abroad_origins(required)


def abroad_equivalents(text, required):
    """The title with each named destination replaced by the preset's "abroad" wording:
    "работа в германии" also reads as "работа за границей" and, inside Europe, "работа в европе".
    Countries the preset names as origins ("для граждан России") are never abroad."""
    markers, origins = _abroad(tuple(required))
    if not markers:
        return []
    padded = f" {text} "
    return [padded.replace(f" {phrase} ", f" {marker} ").strip()
            for code, phrase in destination_mentions(text, origins)
            for marker in markers if not ABROAD_MARKERS[marker] or code in EUROPE]


def explicit_channel(row):
    kind = (row.get("kind") or "").casefold()
    if kind in {"group", "supergroup", "chat"}:
        return False
    title = row.get("title") or ""
    description = row.get("description") or ""
    return (kind in {"channel", "broadcast"}
            or bool(re.match(r"^\s*(?:telegram\s*[:·–-]?\s*(?:broadcast\s+)?channel|телеграм[-\s]+канал)(?:\s*[:·–|-]|\s*$)", title, re.I))
            or bool(re.match(r"^\s*[\d\s,.]+\s+(?:subscribers|подписчиков|підписників)\b", description, re.I)))


def assess(row, target, filters, *, public=False, checked=False, account_id=None, include_username=True):
    """Return a reversible classification based on the evidence available at this stage."""
    kind = row.get("kind")
    rights = row.get("rights") or {}
    username = row.get("username") or ""
    title = terms(row.get("title"))
    if public and explicit_channel(row):
        return "rejected", "target_kind"
    if public and not kind:
        # Treat explicit Telegram page labels as hints. Ambiguous contact pages stay in review.
        kind = next((label for label in ("channel", "bot", "profile")
                     if f" {title} ".startswith(f" telegram {label} ")), None)
        if not kind and re.match(r"^\s*[\d\s,.]+\s+(?:subscribers|подписчиков|підписників)\b",
                                 row.get("description") or "", re.IGNORECASE):
            kind = "channel"
    text = terms(f"{row.get('title') or ''} {row.get('description') or ''} {username if include_username else ''}")
    if kind in {"bot", "profile", "user"} or (public and username.lower().endswith("bot")):
        return "rejected", "target_not_group"
    if kind == "channel" or kind and kind not in filters.get("kinds", ["group", "supergroup"]):
        return "rejected", "target_kind"
    if row.get("status") == "unavailable" and not (
        checked and username and kind in {"group", "supergroup"} and row.get("public_access") is False
    ):
        return "rejected", "target_unavailable"
    padded = f" {text} "
    stops = _padded_words((*target.stop_words, *filters.get("stop_words", "").split(",")))
    if any(word and word in padded for word, _ in stops):
        return "irrelevant", "target_stop_word"
    geographic = target.countries or ([filters["geography"]] if filters.get("geography") else [])
    languages = target.languages or ([filters["language"]] if filters.get("language") else [])
    language = row.get("language")
    if language and languages and terms(language) not in {terms(option) for option in languages}:
        return "irrelevant", "target_language"
    country = group_country(row, geographic) if geographic else None
    if country and country not in {country_key(option) for option in geographic}:
        return "irrelevant", "target_country"
    members = row.get("members")
    for key, compare in (("min_members", int.__lt__), ("max_members", int.__gt__)):
        bound = filters.get(key)
        if bound is not None and isinstance(members, int) and compare(members, bound):
            return "irrelevant", "target_members"
    required = target.keywords + [word for words in target.categories.values() for word in words]
    matches = {term for word, term in _padded_words(tuple(required)) if word and word in padded}
    enough = len(matches) >= target.minimum_matches
    # A preset that says "abroad" without naming countries accepts a title naming a foreign destination.
    alternatives = abroad_equivalents(text, required) if not enough and not geographic else []
    for alternative in alternatives:
        matches |= {term for word, term in _padded_words(tuple(required)) if word and word in f" {alternative} "}
    enough = len(matches) >= target.minimum_matches
    if not enough and "ru" in languages and row.get("language") in (None, "", "ru"):
        stemmed_text = russian_phrase(" | ".join([text, *alternatives]))
        phrases = {russian_phrase(terms(word)) for word in required}
        enough = sum(has_term(stemmed_text, phrase) for phrase in phrases) >= target.minimum_matches
    dimensions = (target.cities, target.professions)
    qualified = all(not values or any(has_term(text, value) for value in values) for values in dimensions) and all(
        not filters.get(field) or has_term(terms(row.get(field)), filters[field]) for field in ("title", "description")
    )
    if not (enough and qualified):
        if checked or (public and row.get("description") and row.get("title")) or (
                not public and (row.get("description") or row.get("title") not in (None, "", username))):
            return "irrelevant", "target_keywords"
        return "review", "target_missing_evidence"
    if not checked:
        return "candidate", "target_match"
    if not username or kind not in {"group", "supergroup"}:
        return "review", "target_missing_evidence"
    if geographic and not country:
        return "review", "target_country_unknown"
    # In a preset about work abroad a general word such as "вахта" alone also finds domestic groups.
    if not geographic and abroad_required(tuple(required)) and not abroad_evidence(
            f"{row.get('title') or ''} {row.get('description') or ''} {username}", _abroad(tuple(required))[1]):
        return "review", "target_abroad_unconfirmed"
    if languages and not language:
        return "review", "target_missing_evidence"
    if members is None and any(filters.get(key) is not None for key in ("min_members", "max_members")):
        return "review", "target_missing_evidence"
    for field, bound, compare in (
        ("slow_mode", filters.get("max_slow_mode"), int.__gt__),
        ("online_count", filters.get("min_online"), int.__lt__),
    ):
        if bound is not None and row.get(field) is None:
            return "review", "target_missing_evidence"
        if bound is not None and compare(row[field], bound):
            return "irrelevant", "target_activity"
    if row.get("public_access") is True and not target.verify_writing:
        return "confirmed", "target_match"
    needs_join = row.get("join_to_send", row.get("membership_required"))
    if row.get("captcha_required") or needs_join or row.get("join_request"):
        return "manual_access", "target_access_required"
    required_rights = {"text", *target.rights} if target.verify_writing else {"text"}
    # Only the rights this preset needs decide: a group that forbids photos still accepts text.
    if row.get("status") == "closed" or any(rights.get(right) is False for right in required_rights):
        return "manual_access", "target_rights"
    own = {}
    if target.verify_writing and target.account_rights:
        own = (row.get("account_rights") or {}) if (
            account_id is not None and row.get("checked_account_id") == account_id) else {}
        if any(own.get(right) is False for right in required_rights):
            return "manual_access", "target_account_rights"
    if row.get("public_access") is False or row.get("status") in {"review", "unavailable"} or any(
            rights.get(right) is not True for right in required_rights):
        return "manual_access", "target_rights_unknown"
    if target.verify_writing and target.account_rights and any(own.get(right) is not True for right in required_rights):
        # Public permissions allow it; the account's own right is known only after joining.
        return "manual_access", "target_account_rights_unknown"
    return "confirmed", "target_match"


EMPLOYMENT = TargetCriteria(categories={
    "Робота в Росії": ["работа в россии", "работа россия", "вакансии россия"],
    "Робота в Білорусі": ["работа в беларуси", "работа беларусь", "вакансии беларусь"],
    "Робота за кордоном": ["работа за границей", "робота за кордоном", "jobs abroad"],
    "Вахтова робота": ["вахта", "вахтовая работа", "работа вахтой"],
    "Пошук роботи": ["ищу работу", "поиск работы", "пошук роботи", "job search"],
    "Вакансії": ["вакансии", "вакансії", "job vacancies"],
    "Професійні чати працевлаштування": ["трудоустройство", "працевлаштування", "job opportunities"],
}, rights=["text"], languages=["ru"])

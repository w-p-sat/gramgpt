import re
from collections import Counter
from datetime import date, datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from parser_geography import POLISH_CITIES, country_key, geographic_text
from parser_targets import has_term, terms

Category = Literal["confirmed", "manual_access", "candidate", "review", "irrelevant", "rejected"]
TriState = Literal["yes", "no", "unknown"]
Values = Annotated[list[Annotated[str, Field(min_length=1, max_length=160)]], Field(max_length=100)]
FACETS = ("countries", "cities", "topics", "languages", "sources")
FLAGS = ("public_access", "history_readable", "text", "join_to_send", "join_request")
UNKNOWN = "__unknown__"
CITY_NAMES = {
    geographic_text(alias): names[0].replace("_", " ")
    for line in POLISH_CITIES.splitlines() if (names := line.split())
    for alias in names
}


class CatalogFilters(BaseModel):
    categories: list[Category] = Field(default_factory=lambda: ["confirmed"], max_length=6)
    countries: Values = Field(default_factory=list)
    cities: Values = Field(default_factory=list)
    topics: Values = Field(default_factory=list)
    languages: Values = Field(default_factory=list)
    sources: Values = Field(default_factory=list)
    keywords: Values = Field(default_factory=list)
    stop_words: Values = Field(default_factory=list)
    search: str = Field("", max_length=160)
    min_members: int | None = Field(None, ge=0)
    max_members: int | None = Field(None, ge=0)
    found_from: date | None = None
    found_to: date | None = None
    checked_from: date | None = None
    checked_to: date | None = None
    public_access: list[TriState] = Field(default_factory=list, max_length=3)
    history_readable: list[TriState] = Field(default_factory=list, max_length=3)
    text: list[TriState] = Field(default_factory=list, max_length=3)
    join_to_send: list[TriState] = Field(default_factory=list, max_length=3)
    join_request: list[TriState] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def ranges_are_ordered(self):
        for low, high in ((self.min_members, self.max_members), (self.found_from, self.found_to),
                          (self.checked_from, self.checked_to)):
            if low is not None and high is not None and low > high:
                raise ValueError("Початок діапазону має бути не пізніше за кінець")
        return self


class CatalogQuery(BaseModel):
    filters: CatalogFilters = Field(default_factory=CatalogFilters)
    sort: Literal["checked", "found", "title", "members"] = "checked"
    direction: Literal["asc", "desc"] = "desc"
    offset: int = Field(0, ge=0)
    limit: int = Field(25, ge=1, le=100)


class CatalogExport(CatalogQuery):
    scope: Literal["filtered", "selected", "confirmed"] = "filtered"
    selected: list[str] = Field(default_factory=list)


def catalog_cities(item, text, city_names):
    text = f" {text} "
    cities = {name for alias, name in CITY_NAMES.items() if f" {alias} " in text}
    for city_name in city_names:
        key = geographic_text(city_name)
        if key and f" {key} " in text:
            cities.add(CITY_NAMES.get(key, city_name))
    city = item.get("city")
    if isinstance(city, str) and city.strip():
        cities.add(CITY_NAMES.get(geographic_text(city), city.strip()))
    return sorted(cities)


def city_key(value):
    key = geographic_text(value)
    return geographic_text(CITY_NAMES[key]) if key in CITY_NAMES else key


def timestamp(value):
    if not value:
        return None
    try:
        value = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def tri_state(value):
    return "yes" if value is True else "no" if value is False else "unknown"


def search_key(value):
    """A group name, @username or t.me link as typed by the operator."""
    value = " ".join((value or "").split()).casefold()
    return re.sub(r"^(?:https?://)?(?:t|telegram)\.me/|^@", "", value).rstrip("/")


def in_range(value, minimum, maximum):
    if minimum is None and maximum is None:
        return True
    return value is not None and (minimum is None or value >= minimum) and (maximum is None or value <= maximum)


def filter_catalog(rows, query, *, facets=False):
    filters = query.filters
    option_values = {key: set() for key in FACETS}
    normalizers = {"countries": country_key, "cities": city_key}
    options = {
        key: {UNKNOWN if value == UNKNOWN else normalizers.get(key, terms)(value)
              for value in getattr(filters, key)}
        for key in FACETS
    }
    categories = filters.categories or ["confirmed"]
    included = [word for word in filters.keywords if terms(word)]
    excluded = [word for word in filters.stop_words if terms(word)]
    selected = set(getattr(query, "selected", []))
    scope = getattr(query, "scope", "filtered")
    needle = search_key(filters.search)
    visible = []
    counts = Counter()
    for row in rows:
        if row["category"] == "confirmed" and row["public_access"] is not True:
            row = {**row, "category": "review", "reason": "target_missing_evidence"}
        if needle and not any(needle in (row.get(key) or "").casefold() for key in ("title", "username")):
            continue
        description = " ".join(row.get(key) or "" for key in ("title", "description", "username"))
        text = terms(description)
        cities = catalog_cities(row, geographic_text(description),
                                set(filters.cities).difference({UNKNOWN}) | set(row["city_names"]))
        topics = {topic for topic, words in row["target_topics"].items()
                  if any(has_term(text, word) for word in words)}
        if row["topic"]:
            topics.add(row["topic"])
        row = {**row, "cities": cities, "topics": sorted(topics)}
        del row["city_names"], row["target_topics"]
        values = {
            "countries": [row["country"]], "cities": row["cities"],
            "topics": row["topics"], "languages": [row["language"]], "sources": row["sources"],
        }
        if facets:
            for key, items in values.items():
                option_values[key].update(value for value in items if value)
        if any(choices and choices.isdisjoint(
            {normalizers.get(key, terms)(value) for value in values[key] if value} or {UNKNOWN}
        ) for key, choices in options.items()):
            continue
        if any(tri_state(row[key]) not in choices for key in FLAGS
               if (choices := getattr(filters, key))):
            continue
        members = row["members"]
        if not in_range(members, filters.min_members, filters.max_members):
            continue
        dates = {"found": timestamp(row["first_seen_at"]), "checked": timestamp(row["checked_at"])}
        if any(not in_range(value.date() if value else None, getattr(filters, f"{key}_from"),
                            getattr(filters, f"{key}_to")) for key, value in dates.items()):
            continue
        if (included and not any(has_term(text, word) for word in included)
                or any(has_term(text, word) for word in excluded)):
            continue
        counts[row["category"]] += 1
        if row["category"] not in categories or scope == "confirmed" and row["category"] != "confirmed":
            continue
        if scope == "selected" and row["key"] not in selected:
            continue
        sort_value = {"members": members, "title": terms(row["title"] or row["username"]) or None,
                      **dates}[query.sort]
        visible.append((sort_value, row))
    visible.sort(key=lambda pair: pair[1]["key"])
    known = sorted((pair for pair in visible if pair[0] is not None), key=lambda pair: pair[0],
                   reverse=query.direction == "desc")
    ordered = [row for _, row in known] + [row for value, row in visible if value is None]
    return ordered, dict(counts), {key: sorted(values, key=str.casefold) for key, values in option_values.items()}

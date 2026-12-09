from itertools import chain

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.sqlite import insert

from group_discovery_models import (
    AUTOMATIC_PRESET, NATIVE_BATCH, SEARCH_BOT, WEB_VERIFICATION, GroupSearchRun, NativeSearchHistory,
)
from parser_geography import country_key, infer_country
from parser_query_expansion import MAX_GENERATED_WORDS, redundant_country_suffix, variants
from parser_targets import TargetCriteria, has_term, terms

NATIVE_BATCH_SIZE = 24


def mode_for(options):
    return (options.get("target") or {}).get("telegram_search", "contacts")


def native_runs(preset_id):
    return select(GroupSearchRun).where(
        func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET) == preset_id,
        func.json_extract(GroupSearchRun.filters, "$." + NATIVE_BATCH).is_not(None),
        func.json_extract(GroupSearchRun.filters, "$." + SEARCH_BOT).is_(None),
        func.json_extract(GroupSearchRun.filters, "$." + WEB_VERIFICATION).is_(None),
    )


async def store_phrase(db, preset_id, mode, phrase, at, metrics):
    if phrase.startswith("@") or not terms(phrase):
        return
    await db.execute(insert(NativeSearchHistory).values(
        preset_id=preset_id, mode=mode, phrase_key=terms(phrase), phrase=phrase, completed_at=at,
        new_groups=metrics.get("new", 0), confirmed_new=metrics.get("confirmed_new", 0), metrics=metrics,
    ).on_conflict_do_nothing())


async def backfill_native_history(db):
    seen = set(await db.execute(select(
        NativeSearchHistory.preset_id, NativeSearchHistory.mode, NativeSearchHistory.phrase_key,
    )))
    runs = await db.scalars(select(GroupSearchRun).where(
        func.json_extract(GroupSearchRun.filters, "$." + NATIVE_BATCH).is_not(None),
        func.json_extract(GroupSearchRun.filters, "$." + AUTOMATIC_PRESET).is_not(None),
    ).order_by(GroupSearchRun.started_at, GroupSearchRun.id))
    pending = []
    for run in runs:
        if run.filters.get(SEARCH_BOT) or run.filters.get(WEB_VERIFICATION):
            continue
        metrics = run.counters.get("query_metrics", {})
        for position, phrase in enumerate(run.queries[:run.position]):
            key = (run.filters[AUTOMATIC_PRESET], mode_for(run.filters), terms(phrase))
            if key in seen or not key[2] or phrase.startswith("@"):
                continue
            seen.add(key)
            entry = metrics.get(str(position), {})
            pending.append(dict(preset_id=key[0], mode=key[1], phrase_key=key[2], phrase=phrase,
                                completed_at=entry.get("at", run.finished_at or run.started_at),
                                new_groups=entry.get("new", 0), confirmed_new=entry.get("confirmed_new", 0),
                                metrics=entry))
    if pending:
        await db.execute(insert(NativeSearchHistory).on_conflict_do_nothing(), pending)


def plan_phrases(options, history, reserved, *, expand, limit=None):
    target_data = options.get("target")
    target = TargetCriteria.model_validate(target_data) if target_data else None
    base = options["queries"]
    allowed = {country_key(country) for country in target.countries} if target else set()
    blocked_words = [*(target.stop_words if target else []), *options.get("filters", {}).get("stop_words", "").split(",")]
    seen = set(reserved)
    selected = []
    # Long preset phrases rarely match short group titles: run them after the short ones.
    deferred = []
    skipped = 0
    filtered = 0

    vocabulary = dict.fromkeys([*target.keywords, *(term for words in target.categories.values() for term in words)]) if target else {}
    seeds = sorted(vocabulary or base, key=lambda query: -history.get(terms(query), 0))
    generated = ((variant, True) for seed in seeds for variant in variants(seed, target)) if target and expand else ()
    for phrase, discovered in chain(((phrase, False) for phrase in base), generated):
        phrase = " ".join(phrase.split())[:160].rstrip()
        key = terms(phrase)
        if not key or phrase.startswith("@"):
            continue
        if key in history or key in seen:
            skipped += 1
            continue
        seen.add(key)
        long = len(key.split()) > MAX_GENERATED_WORDS
        if discovered and long:
            filtered += 1
            continue
        if (target and redundant_country_suffix(phrase, target.countries)
                or any(has_term(key, word) for word in blocked_words)):
            filtered += 1
            continue
        # A foreign location alone must not replace the target geography during expansion.
        location = infer_country(key)
        if allowed and location is not None and location not in allowed:
            filtered += 1
            continue
        if discovered and allowed and location not in allowed and not any(
            has_term(key, country) for country in target.countries
        ):
            filtered += 1
            continue
        (deferred if long else selected).append(phrase)
        if limit is not None and len(selected) >= limit:
            break
    selected = [*selected, *deferred]
    return (selected if limit is None else selected[:limit]), skipped, filtered


async def native_plan(db, preset, *, expand=False, limit=None):
    mode = mode_for(preset.options)
    rows = await db.execute(select(NativeSearchHistory.phrase_key, NativeSearchHistory.confirmed_new).where(
        NativeSearchHistory.preset_id == preset.id, NativeSearchHistory.mode == mode,
    ))
    history = {key: count for key, count in rows}
    active = await db.scalars(native_runs(preset.id).where(
        or_(GroupSearchRun.status.in_(("running", "paused")), GroupSearchRun.task_id.is_not(None)),
    ))
    reserved = {terms(phrase) for run in active if mode_for(run.filters) == mode
                for phrase in run.queries[run.position:]}
    return plan_phrases(preset.options, history, reserved, expand=expand, limit=limit)

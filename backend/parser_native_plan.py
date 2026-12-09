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
# Yield weights per executed phrase: a confirmed target group is the goal, a new group or a
# Telegram result is weaker evidence that a word leads somewhere.
YIELD_WEIGHTS = (10.0, 2.0, 0.2)
PRIOR_STRENGTH = 3


def word_scores(outcomes):
    """Smoothed yield per word from (phrase_key, returned, new_groups, confirmed_new) rows.

    Untried words get an optimistic prior (1.5x the mean) so they are explored, while words
    that repeatedly returned nothing sink.
    """
    totals = {}
    phrases = value = 0
    for key, returned, new, confirmed in outcomes:
        gain = YIELD_WEIGHTS[0] * (confirmed or 0) + YIELD_WEIGHTS[1] * (new or 0) + YIELD_WEIGHTS[2] * (returned or 0)
        phrases += 1
        value += gain
        for word in set(key.split()):
            count, total = totals.get(word, (0, 0.0))
            totals[word] = (count + 1, total + gain)
    prior = 1.5 * value / phrases if phrases else 1.0
    return {word: (total + PRIOR_STRENGTH * prior) / (count + PRIOR_STRENGTH)
            for word, (count, total) in totals.items()}, prior


def diversified(ranked, scores, prior, limit, *, window=600, repeat=0.6):
    """Greedy pick from the best `window`: each word already picked lowers later phrases with it,
    so one batch tests several hypotheses instead of one word with every city."""
    if limit is None:
        return ranked
    pool, rest = ranked[:window], ranked[window:]
    used = {}
    picked = []
    while pool and len(picked) < limit:
        best = max(range(len(pool)), key=lambda index: predicted_yield(terms(pool[index]), scores, prior)
                   * repeat ** sum(used.get(word, 0) for word in terms(pool[index]).split()))
        phrase = pool.pop(best)
        picked.append(phrase)
        for word in terms(phrase).split():
            used[word] = used.get(word, 0) + 1
    return [*picked, *pool, *rest]


def predicted_yield(key, scores, prior):
    words = key.split()
    mean = sum(scores.get(word, prior) for word in words) / len(words)
    return mean * (0.7 if len(words) > 2 else 1.0)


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


def plan_phrases(options, history, reserved, *, expand, limit=None, outcomes=None):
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
        if outcomes is None and limit is not None and len(selected) >= limit:
            break
    if outcomes is not None:
        # Most productive first, from what this preset's phrases actually found.
        scores, prior = word_scores(outcomes)
        selected = diversified(sorted(selected, key=lambda phrase: -predicted_yield(terms(phrase), scores, prior)),
                               scores, prior, limit)
    selected = [*selected, *deferred]
    return (selected if limit is None else selected[:limit]), skipped, filtered


async def native_plan(db, preset, *, expand=False, limit=None):
    mode = mode_for(preset.options)
    rows = (await db.execute(select(
        NativeSearchHistory.phrase_key, NativeSearchHistory.confirmed_new, NativeSearchHistory.new_groups,
        func.json_extract(NativeSearchHistory.metrics, "$.telegram.returned"),
    ).where(NativeSearchHistory.preset_id == preset.id, NativeSearchHistory.mode == mode))).all()
    history = {key: confirmed for key, confirmed, _, _ in rows}
    outcomes = [(key, returned, new, confirmed) for key, confirmed, new, returned in rows]
    active = await db.scalars(native_runs(preset.id).where(
        or_(GroupSearchRun.status.in_(("running", "paused")), GroupSearchRun.task_id.is_not(None)),
    ))
    reserved = {terms(phrase) for run in active if mode_for(run.filters) == mode
                for phrase in run.queries[run.position:]}
    return plan_phrases(preset.options, history, reserved, expand=expand, limit=limit,
                        outcomes=outcomes if expand else None)

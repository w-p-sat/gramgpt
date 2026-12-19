from datetime import datetime, timedelta, timezone
from itertools import chain
from math import ceil

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.sqlite import insert

from group_discovery_models import (
    AUTOMATIC_PRESET, NATIVE_BATCH, NATIVE_CONTINUOUS, SEARCH_BOT, WEB_VERIFICATION, CatalogLedger, DiscoveredGroup,
    GroupSearchRun, NativeSearchHistory,
)
from parser_geography import country_key, infer_country, mentioned_countries
from parser_query_expansion import MAX_GENERATED_WORDS, content_words, redundant_country_suffix, variants
from parser_targets import TargetCriteria, has_term, terms

NATIVE_BATCH_SIZE = 24
# Yield weights per executed phrase: a confirmed target group is the goal, a new group or a
# Telegram result is weaker evidence that a word leads somewhere.
YIELD_WEIGHTS = (10.0, 2.0, 0.2)
PRIOR_STRENGTH = 3
# A template (the phrase without its place names) that found no new group in this many
# phrases is retired; it is retried with a single phrase once its last attempt is this old.
EXHAUST_TRIALS = 8
RETEST_AFTER = timedelta(days=14)
# Share of each batch reserved for short combinations whose template is barely tested.
EXPLORE_SHARE = 0.25
EXPLORE_TRIALS = 3
TEMPLATE_WEIGHT = 2
# Telegram keeps gaining groups, so when no unsearched phrase is left a continuous search repeats
# the phrases that returned groups, each at most once per this period, most productive first.
REFRESH_AFTER = timedelta(days=7)


# Learned vocabulary: words that recur in confirmed target groups' titles far more than in
# the other checked groups become new search seeds, so the preset grows without manual keywords.
LEARNED_MIN_TARGETS = 3
LEARNED_PRECISION = 0.5
LEARNED_LIMIT = 12
GENERIC_WORDS = {
    "чат", "чати", "чаты", "група", "группа", "групи", "группы", "chat", "group", "grupa", "czat", "community",
    "канал", "channel", "official", "офіційний", "официальный", "новини", "новости", "news", "telegram", "tg",
    "для", "and", "the", "або", "или", "наш", "наша", "наші", "наши", "всех", "всіх", "только", "тільки",
}


def canonical(key):
    """Phrases with the same words in another order return the same Telegram results."""
    return " ".join(sorted(set(key.split())))


def learned_terms(target_titles, other_titles, known=(), stop_words=(), limit=LEARNED_LIMIT):
    """Words typical of confirmed targets: frequent there, rare among rejected groups."""
    def words(title):
        return {word for word in terms(title).split()
                if len(word) >= 4 and word.isalpha() and word not in GENERIC_WORDS and not mentioned_countries(word)}

    hits, misses = {}, {}
    for title in target_titles:
        for word in words(title):
            hits[word] = hits.get(word, 0) + 1
    for title in other_titles:
        for word in words(title):
            misses[word] = misses.get(word, 0) + 1
    blocked = {terms(word) for word in stop_words}
    known = {word for phrase in known for word in terms(phrase).split()}
    ranked = []
    for word, count in hits.items():
        precision = count / (count + misses.get(word, 0))
        if count >= LEARNED_MIN_TARGETS and precision >= LEARNED_PRECISION and word not in known and word not in blocked:
            ranked.append((count * precision, word))
    return [word for _, word in sorted(ranked, reverse=True)[:limit]]


def template_of(key):
    """The search pattern of a phrase: its words without place names ("pesel ukr" for "pesel ukr radom")."""
    words = key.split()
    kept, index = [], 0
    while index < len(words):
        if index + 1 < len(words) and mentioned_countries(f"{words[index]} {words[index + 1]}")                 and not mentioned_countries(words[index]) and not mentioned_countries(words[index + 1]):
            index += 2  # a two-word place such as "zielona góra"
            continue
        if not mentioned_countries(words[index]):
            kept.append(words[index])
        index += 1
    return " ".join(kept)


def gain_of(returned, new, confirmed):
    return YIELD_WEIGHTS[0] * (confirmed or 0) + YIELD_WEIGHTS[1] * (new or 0) + YIELD_WEIGHTS[2] * (returned or 0)


class YieldModel:
    """Search strategy learned from executed phrases; rebuilt from stored history after every restart."""

    def __init__(self, outcomes, instant=None):
        outcomes = list(outcomes)
        self.instant = instant or datetime.now(timezone.utc)
        self.scores, self.prior = word_scores(outcomes)
        self.templates = {}
        for key, returned, new, confirmed, *rest in outcomes:
            tries, gain, found, last = self.templates.get(template_of(key), (0, 0.0, 0, ""))
            at = (rest[0] or "") if rest else ""
            self.templates[template_of(key)] = (tries + 1, gain + gain_of(returned, new, confirmed),
                                                found + (new or 0), max(last, at))

    def tries(self, key):
        return self.templates.get(template_of(key), (0,))[0]

    def template_score(self, key):
        tries, gain, _, _ = self.templates.get(template_of(key), (0, 0.0, 0, ""))
        return (gain + PRIOR_STRENGTH * self.prior) / (tries + PRIOR_STRENGTH)

    def retired(self, key):
        """None for an open template, "retest" when a retired one is due for one more try, else "retired"."""
        tries, _, found, last = self.templates.get(template_of(key), (0, 0.0, 0, ""))
        if tries < EXHAUST_TRIALS or found:
            return None
        try:
            stamp = datetime.fromisoformat(last)
        except ValueError:
            return "retired"
        stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        return "retest" if self.instant - stamp >= RETEST_AFTER else "retired"

    def predicted(self, key):
        words = key.split()
        total = TEMPLATE_WEIGHT * self.template_score(key) + sum(self.scores.get(word, self.prior) for word in words)
        return total / (TEMPLATE_WEIGHT + len(words)) * (0.7 if len(content_words(key)) > 2 else 1.0)


def word_scores(outcomes):
    """Smoothed yield per word from (phrase_key, returned, new_groups, confirmed_new) rows.

    Untried words get an optimistic prior (1.5x the mean) so they are explored, while words
    that repeatedly returned nothing sink.
    """
    totals = {}
    phrases = value = 0
    for key, returned, new, confirmed, *_ in outcomes:
        gain = gain_of(returned, new, confirmed)
        phrases += 1
        value += gain
        for word in set(key.split()):
            count, total = totals.get(word, (0, 0.0))
            totals[word] = (count + 1, total + gain)
    prior = 1.5 * value / phrases if phrases else 1.0
    return {word: (total + PRIOR_STRENGTH * prior) / (count + PRIOR_STRENGTH)
            for word, (count, total) in totals.items()}, prior


def diversified(ranked, predict, limit, *, window=600, repeat=0.6, used=None):
    """Greedy pick from the best `window`: each word already picked lowers later phrases with it,
    so one batch tests several hypotheses instead of one word with every city."""
    if limit is None:
        return ranked
    pool, rest = ranked[:window], ranked[window:]
    used = {} if used is None else used
    picked = []
    while pool and len(picked) < limit:
        best = max(range(len(pool)), key=lambda index: predict(terms(pool[index]))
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
    statement = insert(NativeSearchHistory).values(
        preset_id=preset_id, mode=mode, phrase_key=terms(phrase), phrase=phrase, completed_at=at,
        new_groups=metrics.get("new", 0), confirmed_new=metrics.get("confirmed_new", 0), metrics=metrics,
    )
    # A refreshed phrase keeps one history row: totals grow, the latest result and time replace the old ones.
    await db.execute(statement.on_conflict_do_update(
        index_elements=[NativeSearchHistory.preset_id, NativeSearchHistory.mode, NativeSearchHistory.phrase_key],
        set_={"completed_at": statement.excluded.completed_at, "metrics": statement.excluded.metrics,
              "new_groups": NativeSearchHistory.new_groups + statement.excluded.new_groups,
              "confirmed_new": NativeSearchHistory.confirmed_new + statement.excluded.confirmed_new},
    ))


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


def adaptive_batch(selected, model, limit):
    """Exploit what found groups, keep a quarter of the batch for short untested patterns,
    and give a retired pattern at most one retest phrase."""
    retests, candidates = set(), []
    for phrase in selected:
        state = model.retired(terms(phrase))
        if state == "retired":
            continue
        if state == "retest":
            if template_of(terms(phrase)) in retests:
                continue
            retests.add(template_of(terms(phrase)))
        candidates.append(phrase)
    ranked = sorted(candidates, key=lambda phrase: -model.predicted(terms(phrase)))
    if limit is None:
        return ranked, len(selected) - len(candidates)
    quota = ceil(limit * EXPLORE_SHARE)
    fresh = sorted((phrase for phrase in ranked if model.tries(terms(phrase)) < EXPLORE_TRIALS
                    and len(content_words(terms(phrase))) <= 2),
                   key=lambda phrase: (len(content_words(terms(phrase))), -model.predicted(terms(phrase))))
    used = {}
    explore = diversified(fresh, model.predicted, quota, used=used)[:quota]
    chosen = set(explore)
    exploit = diversified([phrase for phrase in ranked if phrase not in chosen], model.predicted,
                          limit - len(explore), used=used)
    batch, explore = [], list(explore)
    for phrase in exploit:
        if explore and len(batch) % 4 == 3:
            batch.append(explore.pop(0))
        batch.append(phrase)
    batch = batch[:limit]
    if batch:
        # The best proven pattern runs first even when exploration already used its words.
        best = max(range(len(batch)), key=lambda index: (model.tries(terms(batch[index])) > 0,
                                                          model.predicted(terms(batch[index]))))
        batch.insert(0, batch.pop(best))
    return [*batch, *explore], len(selected) - len(candidates)


def plan_phrases(options, history, reserved, *, expand, limit=None, outcomes=None, instant=None, learned=()):
    target_data = options.get("target")
    target = TargetCriteria.model_validate(target_data) if target_data else None
    base = options["queries"]
    allowed = {country_key(country) for country in target.countries} if target else set()
    blocked_words = [*(target.stop_words if target else []), *options.get("filters", {}).get("stop_words", "").split(",")]
    seen = {canonical(key) for key in reserved}
    executed = {canonical(key) for key in history}
    selected = []
    # Long preset phrases rarely match short group titles: run them after the short ones.
    deferred = []
    skipped = 0
    filtered = 0

    vocabulary = dict.fromkeys([*target.keywords, *(term for words in target.categories.values() for term in words)]) if target else {}
    seeds = [*sorted(vocabulary or base, key=lambda query: -history.get(terms(query), 0)),
             *(word for word in learned if word not in vocabulary)]
    generated = ((variant, True) for seed in seeds for variant in variants(seed, target)) if target and expand else ()
    for phrase, discovered in chain(((phrase, False) for phrase in base), generated):
        phrase = " ".join(phrase.split())[:160].rstrip()
        key = terms(phrase)
        if not key or phrase.startswith("@"):
            continue
        if key in history or canonical(key) in executed or canonical(key) in seen:
            skipped += 1
            continue
        seen.add(canonical(key))
        long = len(content_words(key)) > MAX_GENERATED_WORDS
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
        selected, retired = adaptive_batch(selected, YieldModel(outcomes, instant), limit)
        filtered += retired
    selected = [*selected, *deferred]
    if outcomes is not None and limit is not None and len(selected) < limit:
        selected += refresh_phrases(outcomes, seen, instant, limit - len(selected))
    return (selected if limit is None else selected[:limit]), skipped, filtered


def refresh_phrases(outcomes, reserved, instant, limit):
    """Executed phrases that returned groups and last ran at least REFRESH_AFTER ago, most productive first."""
    instant = instant or datetime.now(timezone.utc)
    due = []
    for key, returned, new, confirmed, *rest in outcomes:
        try:
            stamp = datetime.fromisoformat((rest[0] or "") if rest else "")
        except ValueError:
            continue
        stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        if (returned or new) and instant - stamp >= REFRESH_AFTER and canonical(key) not in reserved:
            due.append((-gain_of(returned, new, confirmed), stamp, key))
    return [key for *_, key in sorted(due)[:limit]]


async def native_plan(db, preset, *, expand=False, limit=None):
    mode = mode_for(preset.options)
    rows = (await db.execute(select(
        NativeSearchHistory.phrase_key, NativeSearchHistory.confirmed_new, NativeSearchHistory.new_groups,
        func.json_extract(NativeSearchHistory.metrics, "$.telegram.returned"), NativeSearchHistory.completed_at,
    ).where(NativeSearchHistory.preset_id == preset.id, NativeSearchHistory.mode == mode))).all()
    history = {key: confirmed for key, confirmed, _, _, _ in rows}
    outcomes = [(key, returned, new, confirmed, at) for key, confirmed, new, returned, at in rows]
    active = await db.scalars(native_runs(preset.id).where(
        or_(GroupSearchRun.status.in_(("running", "paused")), GroupSearchRun.task_id.is_not(None)),
    ))
    reserved = {terms(phrase) for run in active if mode_for(run.filters) == mode
                for phrase in run.queries[run.position:]}
    learned = await preset_learned_terms(db, preset) if expand else ()
    return plan_phrases(preset.options, history, reserved, expand=expand, limit=limit,
                        outcomes=outcomes if expand else None, learned=learned)


async def preset_learned_terms(db, preset):
    target_ids = select(CatalogLedger.telegram_id).where(
        CatalogLedger.preset_id == preset.id, CatalogLedger.telegram_id.is_not(None))
    targets = list(await db.scalars(select(DiscoveredGroup.title).where(DiscoveredGroup.id.in_(target_ids))))
    if len(targets) < LEARNED_MIN_TARGETS:
        return []
    others = list(await db.scalars(select(DiscoveredGroup.title).where(DiscoveredGroup.id.not_in(target_ids))))
    target = preset.options.get("target") or {}
    known = [*preset.options.get("queries", []), *target.get("keywords", []),
             *(word for words in target.get("categories", {}).values() for word in words)]
    return learned_terms(targets, others, known, target.get("stop_words", []))


async def yield_model(db, preset_id, mode):
    rows = await db.execute(select(
        NativeSearchHistory.phrase_key, func.json_extract(NativeSearchHistory.metrics, "$.telegram.returned"),
        NativeSearchHistory.new_groups, NativeSearchHistory.confirmed_new, NativeSearchHistory.completed_at,
    ).where(NativeSearchHistory.preset_id == preset_id, NativeSearchHistory.mode == mode))
    return YieldModel(rows.all())


async def prune_queue(db, run, instant=None):
    """Drop queued phrases of a continuous run whose pattern the statistics have retired.

    Dropped phrases stay in the run's history with the reason; nothing is re-run or deleted.
    """
    if not run.filters.get(NATIVE_CONTINUOUS) or run.position >= len(run.queries):
        return []
    model = await yield_model(db, run.filters[AUTOMATIC_PRESET], mode_for(run.filters))
    if instant:
        model.instant = instant
    tail = run.queries[run.position:]
    keep = [phrase for phrase in tail if phrase.startswith("@") or model.retired(terms(phrase)) != "retired"]
    if len(keep) == len(tail):
        return []
    dropped = [phrase for phrase in tail if phrase not in keep]
    stamp = model.instant.isoformat()
    run.queries = [*run.queries[:run.position], *keep]
    run.counters = {**run.counters, "dropped_queries": [
        *run.counters.get("dropped_queries", []),
        *({"phrase": phrase, "reason": "retired_template", "template": template_of(terms(phrase)), "at": stamp}
          for phrase in dropped),
    ]}
    return dropped

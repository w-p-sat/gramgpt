import ctypes
import csv
import hashlib
import itertools
import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError

from parser_catalog import CATALOG, lookup_usernames
from parser_query_expansion import redundant_country_suffix, unique_phrases, variants
from parser_source_registry import now
from parser_web_providers import KEYLESS, PROVIDERS, USERNAME, QuotaError, current_archive, query_results, serper_available, tavily_available, username
from parser_targets import TARGET_GROUPS, TargetCriteria, assess, explicit_channel, has_term, terms

WEB_DB = CATALOG.with_name("parser_v3_web.db")
EXPANSION_PROVIDERS = {"exa", "serper", "tavily"}
EXPANSION_BATCH = 32
SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL DEFAULT 'stopped',
    options TEXT NOT NULL DEFAULT '{}', next_at TEXT, run_id INTEGER
);
INSERT OR IGNORE INTO config(id) VALUES (1);
CREATE TABLE IF NOT EXISTS engine (
    id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, secret BLOB, cap INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'ready', retry_after TEXT, remaining_remote INTEGER,
    free_account INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS request (
    id INTEGER PRIMARY KEY, provider TEXT NOT NULL, query TEXT NOT NULL, at TEXT NOT NULL,
    cycle TEXT NOT NULL, status TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0, new_groups INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS free_credit (
    provider TEXT PRIMARY KEY, remaining INTEGER NOT NULL CHECK(remaining>=0),
    cycle TEXT NOT NULL, confirmed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS request_cycle ON request(provider,cycle);
CREATE INDEX IF NOT EXISTS request_query ON request(provider,query,at);
CREATE INDEX IF NOT EXISTS request_at ON request(at);
CREATE TABLE IF NOT EXISTS pending (
    request_id INTEGER NOT NULL, username TEXT NOT NULL, run_id INTEGER,
    PRIMARY KEY(request_id, username)
);
CREATE TABLE IF NOT EXISTS scan (
    id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, completed_at TEXT
);
CREATE TABLE IF NOT EXISTS scan_work (
    scan_id INTEGER NOT NULL, provider TEXT NOT NULL, position INTEGER NOT NULL, query TEXT NOT NULL,
    state TEXT NOT NULL, request_id INTEGER,
    PRIMARY KEY(scan_id, provider, position)
);
CREATE TABLE IF NOT EXISTS web_link_count (
    request_id INTEGER PRIMARY KEY, found INTEGER NOT NULL, repeated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS scan_scope (
    scope TEXT PRIMARY KEY, scan_id INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS bot_search_cursor (
    token TEXT PRIMARY KEY, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS web_candidate (
    request_id INTEGER NOT NULL, fingerprint TEXT NOT NULL, name TEXT, outcome TEXT NOT NULL,
    reason TEXT NOT NULL, duplicate INTEGER NOT NULL DEFAULT 0, added INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(request_id,fingerprint)
);
CREATE INDEX IF NOT EXISTS web_candidate_identity ON web_candidate(fingerprint);
CREATE INDEX IF NOT EXISTS pending_username_nocase ON pending(username COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS web_identity (
    fingerprint TEXT PRIMARY KEY, telegram_id INTEGER, checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidate_verification (
    id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL DEFAULT 'stopped', run_started_at TEXT
);
INSERT OR IGNORE INTO candidate_verification(id) VALUES (1);
CREATE TABLE IF NOT EXISTS verification_batch (
    run_id INTEGER PRIMARY KEY, started_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS verification_owner (
    username TEXT PRIMARY KEY COLLATE NOCASE, account_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS candidate_completion (
    request_id INTEGER NOT NULL, fingerprint TEXT NOT NULL, checked_at TEXT NOT NULL,
    PRIMARY KEY(request_id,fingerprint)
);
CREATE TABLE IF NOT EXISTS web_target_decision (
    request_id INTEGER NOT NULL, fingerprint TEXT NOT NULL, criteria TEXT NOT NULL,
    category TEXT NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY(request_id,fingerprint)
);
CREATE TABLE IF NOT EXISTS web_candidate_evidence (
    request_id INTEGER NOT NULL, fingerprint TEXT NOT NULL, metadata TEXT NOT NULL,
    PRIMARY KEY(request_id,fingerprint)
);
CREATE TABLE IF NOT EXISTS web_request_preset (
    request_id INTEGER PRIMARY KEY, preset_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS request_by_preset ON web_request_preset(preset_id,request_id);
CREATE TABLE IF NOT EXISTS confirmed_discovery (
    preset_id INTEGER NOT NULL, telegram_id INTEGER NOT NULL, request_id INTEGER NOT NULL,
    PRIMARY KEY(preset_id,telegram_id)
);
CREATE INDEX IF NOT EXISTS confirmed_discovery_request ON confirmed_discovery(request_id);
CREATE TABLE IF NOT EXISTS web_verification_check (
    criteria TEXT NOT NULL, fingerprint TEXT NOT NULL, revision TEXT NOT NULL,
    checked_at TEXT NOT NULL, category TEXT NOT NULL, reason TEXT NOT NULL, source TEXT,
    PRIMARY KEY(criteria,fingerprint)
);
"""


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.c_void_p)]


def protect(value, *, decrypt=False):
    raw = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.addressof(raw))
    output = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(Blob)]
    function.restype = ctypes.c_int
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        free(output.data)


def connect(path=WEB_DB):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def init(path=WEB_DB):
    with closing(connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL").fetchone()
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            if "free_account" not in {row["name"] for row in db.execute("PRAGMA table_info(engine)")}:
                db.execute("ALTER TABLE engine ADD COLUMN free_account INTEGER NOT NULL DEFAULT 0")
                db.executemany("UPDATE engine SET enabled=0 WHERE id=?", ((provider,) for provider in PROVIDERS if provider not in KEYLESS))
            db.executemany("INSERT OR IGNORE INTO engine(id,cap) VALUES(?,?)",
                           ((key, provider[1]) for key, provider in PROVIDERS.items()))
            # A reservation may have reached the upstream before a restart. Do not send it again in this cycle.
            db.execute("UPDATE request SET status='interrupted' WHERE status='reserved'")
            db.execute("UPDATE scan_work SET state='interrupted' WHERE state='sending'")
            for request_id, name in db.execute("SELECT request_id,username FROM pending").fetchall():
                db.execute("INSERT OR IGNORE INTO web_candidate VALUES(?,?,?,'pending','legacy_pending',0,0)",
                           (request_id, fingerprint(normalize_name(name)), normalize_name(name)))
            db.execute("""UPDATE web_candidate AS candidate SET duplicate=1
                WHERE reason='legacy_pending' AND EXISTS(SELECT 1 FROM web_candidate AS older
                WHERE older.fingerprint=candidate.fingerprint AND older.request_id<candidate.request_id)""")
            compact_pending(db)
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS pending_username ON pending(username COLLATE NOCASE)")
            options = json.loads(db.execute("SELECT options FROM config").fetchone()[0])
            if not db.execute("SELECT 1 FROM scan_scope").fetchone():
                legacy = db.execute("SELECT id FROM scan ORDER BY id DESC LIMIT 1").fetchone()
                if legacy:
                    db.execute("INSERT INTO scan_scope VALUES(?,?)", (scope_key(db, options), legacy[0]))
            if (not current_scan(db, options)
                    and db.execute("SELECT 1 FROM engine WHERE enabled=1 LIMIT 1").fetchone()):
                start_scan(db, options, now())


def queries(options):
    if options.get("target") is not None:
        target = TargetCriteria.model_validate(options["target"])
        subjects = [*target.keywords, *(word for words in target.categories.values() for word in words)]
        qualifiers = ["", *target.countries, *target.cities, *target.professions]
        return list(unique_phrases("site:t.me " + text for qualifier, subject in itertools.product(qualifiers, subjects)
                                   if (text := " ".join(f"{subject} {qualifier}".split())[:320])
                                   and not redundant_country_suffix(text, target.countries)))

    def items(key):
        values = options.get(key, "").removeprefix("\ufeff").splitlines()
        if key == "keywords":
            values = [first[0] for line in values if (first := next(csv.reader([line], delimiter=";" if ";" in line else ","), []))]
            if values and values[0].strip().casefold() in {"keyword", "keywords", "ключове слово", "ключові слова"}:
                values = values[1:]
        unique = list(dict.fromkeys(line.strip() for line in values if line.strip()))
        return unique if key == "keywords" else [line[:100] for line in unique[:120]]

    keywords = items("keywords")
    parts = (items("topics"), items("countries"), items("cities"), items("professions"))
    combinations = (
        " ".join(filter(None, combination)) for combination in itertools.islice(
            itertools.product(*(values or [""] for values in parts)), 400,
        )
    )
    output = {}
    for term in itertools.chain(keywords, combinations):
        term = " ".join(term.split())[:320]
        if term:
            output.setdefault(term.casefold(), "site:t.me " + term)
    return list(output.values())


def cycle(provider):
    return "total" if PROVIDERS[provider][2] == "total" else now().strftime("%Y-%m")


def usage(db, provider):
    return db.execute("SELECT count(*) FROM request WHERE provider=? AND cycle=?",
                      (provider, cycle(provider))).fetchone()[0]

def preset_usage(db, provider, preset_id):
    if preset_id is None:
        return usage(db, provider)
    return db.execute("""SELECT count(*) FROM request r JOIN web_request_preset p ON p.request_id=r.id
                         WHERE provider=? AND cycle=? AND preset_id=?""", (provider, cycle(provider), preset_id)).fetchone()[0]


def scope_key(db, options):
    enabled = [row[0] for row in db.execute("SELECT id FROM engine WHERE enabled=1 ORDER BY id")]
    return fingerprint(json.dumps([options.get("preset_id"), queries(options), provider_caps(options), enabled], sort_keys=True))


def current_scan(db, options):
    return db.execute("SELECT s.* FROM scan s JOIN scan_scope p ON s.id=p.scan_id WHERE p.scope=?",
                      (scope_key(db, options),)).fetchone()


def status(path=WEB_DB):
    with closing(connect(path)) as db:
        db.execute("BEGIN")
        config = dict(db.execute("SELECT * FROM config").fetchone())
        config["options"] = json.loads(config["options"])
        caps = provider_caps(config["options"])
        preset_id = config["options"].get("preset_id")
        instant = now()
        engines = []
        for row in db.execute("SELECT * FROM engine ORDER BY id"):
            name, maximum, period, terms = PROVIDERS[row["id"]]
            used = usage(db, row["id"])
            local_remaining = max(0, row["cap"] - used)
            preset_cap = caps.get(row["id"], 0) if caps is not None else None
            used_by_preset = preset_usage(db, row["id"], preset_id) if preset_cap is not None else None
            preset_remaining = max(0, preset_cap - used_by_preset) if preset_cap is not None else None
            remaining = min(local_remaining, preset_remaining) if preset_remaining is not None else local_remaining
            free = free_balance(db, row["id"]) if row["id"] not in KEYLESS else None
            engine_status = row["status"]
            if row["id"] not in KEYLESS:
                remaining = min(remaining, free or 0)
                if row["enabled"] and not free and engine_status in {"ready", "free_credit_required"}:
                    engine_status = "free_credit_required" if free is None else "free_credit_exhausted"
            if row["status"] in {"quota", "local_quota"} and row["retry_after"] and row["retry_after"] > instant.isoformat():
                remaining = 0
            elif row["id"] in {"tavily", "serper"} and row["remaining_remote"] is not None:
                remaining = min(remaining, max(0, row["remaining_remote"]))
            new, last_ok, errors = db.execute("""SELECT coalesce(sum(new_groups),0),
                max(at) FILTER (WHERE status='ok'), count(*) FILTER (WHERE status IN ('error','auth_error','gateway_timeout','quota','rate_limited'))
                FROM request WHERE provider=?""", (row["id"],)).fetchone()
            last_error = db.execute("""SELECT status,at FROM request WHERE provider=?
                AND status NOT IN ('ok','reserved') ORDER BY id DESC LIMIT 1""", (row["id"],)).fetchone()
            found, duplicates, verified = db.execute("""SELECT count(*),
                coalesce(sum(c.duplicate=1 OR c.outcome='duplicate'),0),
                count(DISTINCT CASE WHEN c.outcome IN ('open','closed','review') THEN c.fingerprint END)
                FROM web_candidate c JOIN request r ON r.id=c.request_id
                WHERE r.provider=? AND c.outcome!='invalid_link'""", (row["id"],)).fetchone()
            engines.append({"id": row["id"], "name": name, "maximum": maximum, "period": period, "terms": terms,
                            "enabled": bool(row["enabled"]), "has_key": row["secret"] is not None, "cap": row["cap"],
                            "free_account": bool(row["free_account"]), "free_remaining": free,
                            "used": used, "remaining": remaining, "status": engine_status, "new_groups": new,
                            "local_remaining": local_remaining, "preset_cap": preset_cap, "preset_used": used_by_preset,
                            "preset_remaining": preset_remaining, "local_reset_at": quota_reset(row["id"], instant) if period == "month" else None,
                            "reported_remote_remaining": row["remaining_remote"] if row["status"] != "local_quota" else None,
                            "retry_after": row["retry_after"],
                            "next_retry_at": row["retry_after"] if row["retry_after"]
                            and instant.isoformat() < row["retry_after"] < "9999" else None,
                            "last_success_at": last_ok, "errors": errors,
                            "last_failure": dict(last_error) if last_error else None,
                            "found_candidates": found, "duplicates": duplicates, "verified_groups": verified,
                            "confirmed_new": db.execute("""SELECT count(*) FROM confirmed_discovery d
                                JOIN request r ON r.id=d.request_id WHERE r.provider=?
                                AND (? IS NULL OR d.preset_id=?)""", (row["id"], preset_id, preset_id)).fetchone()[0]})
        scan = current_scan(db, config["options"])
        progress = {}
        for engine in engines:
            key = engine["id"]
            if not engine["enabled"]:
                continue
            if scan:
                totals = dict(db.execute("SELECT state,count(*) FROM scan_work WHERE scan_id=? AND provider=? GROUP BY state",
                                         (scan["id"], key)))
                current = db.execute("""SELECT query FROM scan_work WHERE scan_id=? AND provider=?
                    AND state IN ('pending','sending') ORDER BY position LIMIT 1""", (scan["id"], key)).fetchone()
                progress[key] = {"processed": totals.get("done", 0), "cached": totals.get("cached", 0),
                                 "interrupted": totals.get("interrupted", 0),
                                 **({"deferred_by_error": totals["deferred_error"]} if totals.get("deferred_error") else {}),
                                 **({"retry_exhausted": totals["retry_exhausted"]} if totals.get("retry_exhausted") else {}),
                                 **({"deferred_by_quota": totals["preset_quota"]} if totals.get("preset_quota") else {}),
                                 "remaining": totals.get("pending", 0) + totals.get("sending", 0),
                                 **({"in_flight": totals["sending"]} if totals.get("sending") else {}),
                                 "current": current[0].removeprefix("site:t.me ") if current else None}
            else:
                planned = choices_for(key, config["options"])
                progress[key] = {"processed": 0, "cached": 0, "interrupted": 0,
                                 "remaining": len(planned), "current": planned[0].removeprefix("site:t.me ") if planned else None}
        available = [engine for engine in engines if engine["enabled"] and (caps is None or engine["id"] in caps)]
        running = any(item.get("in_flight") for item in progress.values())
        ready = any(engine["remaining"] and engine["status"] != "auth_error"
                    and not (engine["retry_after"] and engine["retry_after"] > instant.isoformat())
                    and progress.get(engine["id"], {}).get("remaining") for engine in available)
        wait_reason = None
        if config["state"] == "running" and not running and not ready:
            wait_reason = ("no_sources" if not available else
                           "sources_unavailable" if any(progress.get(e["id"], {}).get("remaining")
                                                        for e in available) else "no_new_queries")
        cycle_wait = bool(config["state"] == "running" and config["next_at"] and config["next_at"] > instant.isoformat()
                          and not (scan and not scan["completed_at"]))
        for engine in engines:
            engine["wait_reason"], engine["wait_until"] = engine_wait(
                engine, config, caps, progress.get(engine["id"], {}), instant, cycle_wait=cycle_wait)
            engine["requests_done"] = db.execute(
                "SELECT count(*) FROM request WHERE provider=? AND status='ok'", (engine["id"],)).fetchone()[0]
        return {**config, "engines": engines, "progress": progress, "waiting_reason": wait_reason,
                "waiting_for_cycle": bool(config["state"] == "running" and config["next_at"]
                                          and config["next_at"] > now().isoformat()
                                          and not (scan and not scan["completed_at"])),
                "cycle_active": bool(scan and not scan["completed_at"]),
                "pending": db.execute("SELECT count(DISTINCT username) FROM pending").fetchone()[0]}


def refresh_schedule(db, options):
    scan = current_scan(db, options)
    next_at = None
    if scan and scan["completed_at"]:
        next_at = (datetime.fromisoformat(scan["completed_at"]) + timedelta(minutes=options.get("minutes", 60))).isoformat()
    db.execute("UPDATE config SET next_at=? WHERE id=1", (next_at,))


def engine_wait(engine, config, caps, progress, instant, *, cycle_wait):
    """Why this source sends nothing now, and until when. (None, None) while it works."""
    later = engine["next_retry_at"]
    if not engine["enabled"]:
        return "disabled", None
    if caps is not None and engine["id"] not in caps:
        return "not_in_preset", None
    if engine["status"] in {"auth_error", "free_credit_required", "free_credit_exhausted"}:
        return engine["status"], None
    if engine["status"] in {"quota", "local_quota"}:
        return engine["status"], later
    if not engine["local_remaining"]:
        return "local_quota", engine["local_reset_at"]
    if engine["preset_remaining"] == 0:
        return "preset_quota", engine["local_reset_at"]
    if config["state"] != "running":
        return config["state"], None
    if later and later > instant.isoformat():
        return {"ready": "pacing"}.get(engine["status"], engine["status"]), later
    if progress.get("in_flight"):
        return None, None
    if not progress.get("remaining"):
        return ("waiting_cycle", config["next_at"]) if cycle_wait else ("no_new_queries", config["next_at"])
    return ("waiting_cycle", config["next_at"]) if cycle_wait else (None, None)


def configure(options, path=WEB_DB, *, selection=False):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        config = db.execute("SELECT options,state,run_id FROM config").fetchone()
        prior = json.loads(config["options"])
        if selection and (config["state"] == "running" or db.execute(
                "SELECT 1 FROM candidate_verification WHERE state='running'").fetchone()):
            raise ValueError("Призупиніть вебпошук і перевірку перед зміною пресету")
        active_batch = config["run_id"] or db.execute("SELECT 1 FROM verification_batch LIMIT 1").fetchone()
        # Changing the verification accounts is allowed: reconcile stops the batches of removed
        # accounts and returns their unchecked names to the queue.
        if active_batch and any(prior.get(key) != options.get(key) for key in
                ("preset_id", "target", "target_filters")):
            raise ValueError("Зупиніть поточну партію перевірки перед зміною пресету")
        db.execute("UPDATE config SET options=? WHERE id=1", (json.dumps(options, ensure_ascii=False),))
        if prior.get("preset_id") != options.get("preset_id"):
            # GramGPT's own pause after empty answers was earned by the previous preset's phrases.
            db.execute("UPDATE engine SET status='ready',retry_after=NULL WHERE status='low_yield'")
        refresh_schedule(db, options)


def free_balance(db, provider):
    row = db.execute("SELECT remaining FROM free_credit WHERE provider=? AND cycle=?",
                     (provider, cycle(provider))).fetchone()
    return row[0] if row else None


def engine_config(provider, enabled, cap, key, remove, free_account, path=WEB_DB, *, free_credits=None):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT secret,enabled,cap,status,free_account FROM engine WHERE id=?", (provider,)).fetchone()
        if key and not free_account:
            raise ValueError("Підтвердьте безкоштовний акаунт без способу оплати й автоматичних поповнень")
        same_key = bool(key and row["secret"] and protect(row["secret"], decrypt=True) == key.encode())
        secret = None if remove else protect(key.encode()) if key and not same_key else row["secret"]
        confirmed = bool(secret and (row["free_account"] if free_account is None else free_account))
        if free_credits is not None:
            if provider in KEYLESS or remove or not secret or free_account is not True:
                raise ValueError("Підтвердьте безкоштовний режим для цього ключа й залишку")
            if not 0 <= free_credits <= PROVIDERS[provider][1]:
                raise ValueError("Некоректний залишок безкоштовних запитів")
            if db.execute("SELECT 1 FROM request WHERE provider=? AND status='reserved'", (provider,)).fetchone():
                raise ValueError("Дочекайтеся завершення поточного запиту джерела")
        if remove or (key and not same_key) or free_account is False:
            db.execute("DELETE FROM free_credit WHERE provider=?", (provider,))
        if free_credits is not None:
            db.execute("""INSERT INTO free_credit VALUES(?,?,?,?) ON CONFLICT(provider) DO UPDATE SET
                       remaining=CASE WHEN free_credit.cycle=excluded.cycle AND free_credit.confirmed=excluded.confirmed
                                      THEN free_credit.remaining ELSE excluded.remaining END,
                       cycle=excluded.cycle,confirmed=excluded.confirmed""",
                       (provider, free_credits, cycle(provider), free_credits))
        if enabled and provider not in KEYLESS and not confirmed:
            raise ValueError("Потрібні ключ та підтвердження безкоштовного режиму")
        reset = bool(remove or ((key or free_credits is not None) and row["status"] not in {"quota", "rate_limited"})
                     or (cap != row["cap"] and row["status"] == "local_quota"))
        db.execute("""UPDATE engine SET enabled=?,cap=?,secret=?,free_account=?,
            status=CASE WHEN ? THEN 'ready' ELSE status END,
            retry_after=CASE WHEN ? THEN NULL ELSE retry_after END,
            remaining_remote=CASE WHEN ? THEN NULL ELSE remaining_remote END WHERE id=?""",
                   (int(enabled and not remove), cap, secret, int(confirmed),
                    reset, reset, reset, provider))
        if bool(row["enabled"]) != bool(enabled and not remove):
            refresh_schedule(db, json.loads(db.execute("SELECT options FROM config WHERE id=1").fetchone()[0]))


def control(mode, path=WEB_DB):
    with closing(connect(path)) as db, db:
        db.execute("UPDATE config SET state=? WHERE id=1", (mode,))


def history(path=WEB_DB, offset=0):
    with closing(connect(path)) as db:
        return [dict(row) for row in db.execute("SELECT * FROM request ORDER BY id DESC LIMIT 25 OFFSET ?", (offset,))]


def fingerprint(value):
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def normalize_name(name):
    return name.strip().lower().removeprefix("@")


def compact_pending(db):
    seen = set()
    removed = 0
    for row in db.execute("""SELECT rowid,request_id,username FROM pending
                            ORDER BY run_id IS NULL,request_id,rowid""").fetchall():
        name = normalize_name(row["username"])
        if name in seen:
            db.execute("DELETE FROM pending WHERE rowid=?", (row["rowid"],))
            db.execute("""UPDATE web_candidate SET outcome='duplicate',reason='already_queued',duplicate=1
                          WHERE request_id=? AND fingerprint=?""", (row["request_id"], fingerprint(name)))
            removed += 1
        else:
            seen.add(name)
            if name != row["username"]:
                db.execute("UPDATE pending SET username=? WHERE rowid=?", (name, row["rowid"]))
    return removed


def recent_discovered(catalog, names, at):
    path = catalog.with_name("gramgpt.db")
    if not names or not path.is_file():
        return set()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='discovered_groups'").fetchone():
            return set()
        placeholders = ",".join("?" for _ in names)
        return {row[0] for row in db.execute(
            f"SELECT lower(username) FROM discovered_groups WHERE lower(username) IN ({placeholders}) AND checked_at>=?",
            (*names, (at - timedelta(days=7)).isoformat()),
        )}


def known_candidates(catalog, names, at):
    return {**dict.fromkeys(recent_discovered(catalog, names, at), "recent_telegram_verification"),
            **dict.fromkeys(lookup_usernames(catalog, names), "username_already_in_catalog")}


def queued_duplicate(db, name, at):
    if db.execute("SELECT 1 FROM pending WHERE username=? COLLATE NOCASE", (name,)).fetchone():
        return "already_queued"
    return recent_verdict(db, name, at)


def recent_verdict(db, name, at):
    return cached_verdicts(db, at, fingerprint(name)).get(fingerprint(name))


def cached_verdicts(db, at, identity=None):
    where, args = ("AND i.fingerprint=?", (identity,)) if identity else ("", ())
    return dict(db.execute(f"""SELECT i.fingerprint,
        CASE WHEN i.telegram_id IS NULL AND EXISTS (
            SELECT 1 FROM web_candidate c WHERE c.fingerprint=i.fingerprint AND c.outcome='channel'
              AND c.reason='telegram_broadcast_channel'
        ) THEN 'cached_telegram_channel'
        WHEN i.checked_at>=? THEN 'recent_telegram_verification' END AS reason
        FROM web_identity i WHERE i.checked_at>=? {where} AND reason IS NOT NULL""",
        ((at - timedelta(days=7)).isoformat(), (at - timedelta(days=30)).isoformat(), *args)))


def provider_caps(options):
    return options["target"].get("providers", {}) if options.get("target") is not None else None


def active_target(path=WEB_DB):
    if not path.exists():
        return None, {}
    with closing(connect(path)) as db:
        row = db.execute("SELECT options FROM config WHERE id=1").fetchone()
    options = json.loads(row["options"]) if row else {}
    return (TargetCriteria.model_validate(options["target"]) if options.get("target") is not None else None,
            options.get("target_filters", {}))


def verification_accounts(options):
    pool = options.get("verification_accounts")
    if pool is not None:
        return pool
    return [options["verification_account"]] if options.get("verification_account") else []


def parser_account_pool(path):
    """Accounts chosen for native parser search, or None before the parser settings exist."""
    if not path.exists():
        return None
    with closing(connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='config'").fetchone():
            return None
        row = db.execute("SELECT options FROM config WHERE id=1").fetchone()
    if row is None:
        return None
    options = json.loads(row["options"])
    if options.get("native_accounts") is not None:
        return options["native_accounts"]
    # Without any saved choice manual runs keep their own account; an explicitly empty choice restricts them.
    if options.get("verification_accounts") is None and not options.get("verification_account"):
        return None
    return verification_accounts(options)


def verification_owners(path):
    if not path.exists():
        return {}
    with closing(connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='verification_owner'").fetchone():
            return {}
        return dict(db.execute("SELECT username,account_id FROM verification_owner"))


def preset_options(current, preset):
    options = preset.options
    target = TargetCriteria.model_validate(options.get("target") or {"keywords": options["queries"]})
    saved = current.get("preset_account_pools", {}).get(str(preset.id))
    defaults = current.get("account_defaults", current) if saved is None else saved
    native = defaults.get("native_accounts")
    if saved is None and current.get("native_accounts") is not None:
        # A preset applied for the first time keeps the parser accounts chosen now instead of
        # falling back to the candidate-verification pool.
        native = current["native_accounts"]
    return {**current, "preset_id": preset.id, "preset_name": preset.name, "target": target.model_dump(),
            "target_filters": {**options.get("filters", {}), "check_rights": target.verify_writing},
            "verification_accounts": defaults.get("verification_accounts"),
            "native_accounts": native, "bot_account": defaults.get("bot_account"),
            "bot_accounts": defaults.get("bot_accounts"),
            "verification_account": (next(iter(verification_accounts(defaults)), None)
                                     if defaults.get("verification_accounts") is not None
                                     else (options.get("account_id") if saved is None else None)
                                     or defaults.get("verification_account")),
            "minutes": target.minutes}


def raw_target_key(target, filters):
    criteria = target.model_dump(exclude={"providers", "minutes"})
    return fingerprint(json.dumps([criteria, filters], sort_keys=True, ensure_ascii=False))


def target_key(target, filters):
    return raw_target_key(target, {**(filters or {}), "check_rights": target.verify_writing})


EVIDENCE_FIELDS = ("title", "description", "kind", "language", "country", "members", "status")
WEB_EVIDENCE_TTL = timedelta(hours=24)


def web_findings(db, target, filters, *, at=None):
    """Evaluate the same persisted provider observations used by discovery and the fallback queue."""
    at = at or now()
    since = (at - WEB_EVIDENCE_TTL).isoformat()
    observations = {}
    identities = {}
    for row in db.execute("""SELECT e.fingerprint,e.metadata,r.provider,r.at,c.name,r.id
        FROM web_candidate_evidence e JOIN request r ON r.id=e.request_id
        JOIN web_candidate c ON c.request_id=e.request_id AND c.fingerprint=e.fingerprint
        WHERE r.status='ok' AND r.at BETWEEN ? AND ? AND c.name IS NOT NULL
        ORDER BY r.at DESC,r.id DESC""", (since, at.isoformat())):
        name = row["name"]
        if username("https://t.me/" + name) != name:
            continue
        identities.setdefault(row["fingerprint"], (name, row["id"]))
        observations.setdefault(row["fingerprint"], []).append(
            (row["provider"], row["at"], json.loads(row["metadata"])))
    telegram = cached_verdicts(db, at)
    findings = {}
    for identity, rows in observations.items():
        if identity in telegram:
            continue
        name, request_id = identities[identity]
        # Search snippets can contradict a type claim. They cannot establish a group or supply missing fields.
        directory = [(stamp, item) for provider, stamp, item in rows if provider == "telediscover"]
        group_hint = any(item.get("kind") in {"group", "supergroup", "chat"} for _, _, item in rows)
        channel_hint = any(explicit_channel(item) for _, _, item in rows)
        result = {"username": name, "fingerprint": identity, "request_id": request_id, "category": "review",
                  "reason": "web_evidence_insufficient", "revision": fingerprint(json.dumps(rows, sort_keys=True))}
        if (group_hint and channel_hint) or any(item.get("conflicting_metadata") for _, _, item in rows):
            result["reason"] = "web_evidence_conflict"
        elif directory:
            verdicts = []
            for stamp, item in directory:
                evidence = {**item, "username": name, "public_access": True}
                if item.get("kind") == "channel":
                    verdicts.append(("rejected", "target_kind", stamp, evidence))
                    continue
                if (item.get("kind") not in {"group", "supergroup"} or
                        not all(isinstance(item.get(key), str) and terms(item[key]) for key in ("title", "description", "language"))
                        or type(item.get("members")) is not int or item["members"] < 0):
                    verdicts.append(("review", "web_evidence_insufficient", stamp, evidence))
                    continue
                verdicts.append((*assess(evidence, target, filters, checked=True, include_username=False), stamp, evidence))
            category, reason, stamp, evidence = verdicts[0]
            compared_fields = ("kind", "language", "country", "title")
            disagreements = any(len({terms(item[3][field]) for item in verdicts
                                     if isinstance(item[3].get(field), str) and terms(item[3][field])}) > 1
                                for field in compared_fields)
            if len({item[0] for item in verdicts}) > 1 or disagreements:
                result["reason"] = "web_evidence_conflict"
            else:
                result.update(category=category, reason=reason, evidence=evidence, checked_at=stamp,
                              source="telediscover",
                              source_url=f"https://telediscover.com/{evidence['kind']}/{name}")
                if category in TARGET_GROUPS:
                    result["first_seen_at"] = db.execute("""SELECT min(r.at) FROM web_candidate c
                        JOIN request r ON r.id=c.request_id WHERE c.fingerprint=? AND r.status='ok'""",
                        (identity,)).fetchone()[0]
        findings[name] = result
    return findings


def read_web_findings(path, target, filters):
    if not path.exists():
        return {}
    with closing(connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_candidate_evidence'").fetchone():
            return {}
        return web_findings(db, target, filters)


def record_web_checks(path):
    at = now()
    with closing(connect(path)) as db, db:
        row = db.execute("""SELECT options FROM config WHERE state='running'
            OR (SELECT state FROM candidate_verification WHERE id=1)='running'""").fetchone()
        if row is None:
            return
        options = json.loads(row["options"])
        if options.get("target") is None:
            return
        target = TargetCriteria.model_validate(options["target"])
        filters = options.get("target_filters", {})
        criteria = target_key(target, filters)
        findings = web_findings(db, target, filters, at=at)
        revisions = dict(db.execute("SELECT fingerprint,revision FROM web_verification_check WHERE criteria=?", (criteria,)))
        db.executemany("""INSERT INTO web_verification_check VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(criteria,fingerprint) DO UPDATE SET revision=excluded.revision,checked_at=excluded.checked_at,
                category=excluded.category,reason=excluded.reason,source=excluded.source
            WHERE revision!=excluded.revision""",
                       ((criteria, item["fingerprint"], item["revision"], at.isoformat(), item["category"], item["reason"],
                         item.get("source")) for item in findings.values()
                        if revisions.get(item["fingerprint"]) != item["revision"]))


def capture(db, request_id, links, known, *, target=None, filters=None, verify_unclassified=False):
    names = set()
    repeats = 0
    captured_evidence = {}
    # Prefer rows with metadata when a provider returns both a bare link and a search result.
    for result in sorted(links, key=lambda item: not isinstance(item, dict)):
        row = result if isinstance(result, dict) else {"url": result}
        link = row["url"]
        name = username(link, allow_bot=True)
        identity = fingerprint(name or str(link))
        if name:
            duplicate_reason = known.get(name) or queued_duplicate(db, name, now())
            outcome, reason = ("duplicate", duplicate_reason) if duplicate_reason else ("pending", "awaiting_telegram")
            decision = (("rejected", "target_kind") if explicit_channel(row) else
                        assess({**row, "username": name}, target, filters, public=True) if target is not None else None)
            if verify_unclassified and decision == ("review", "target_missing_evidence"):
                decision = ("candidate", "awaiting_telegram")
            if decision and not duplicate_reason:
                category, target_reason = decision
                if category != "candidate":
                    outcome, reason = "target_" + category, target_reason
            repeated = bool(db.execute("""SELECT 1 FROM web_candidate WHERE fingerprint=? AND outcome!='invalid_link'
                                          LIMIT 1""", (identity,)).fetchone())
        else:
            outcome, reason, repeated = "invalid_link", "url_not_public_telegram_username", False
        result = db.execute("INSERT OR IGNORE INTO web_candidate VALUES(?,?,?,?,?,?,0)",
                            (request_id, identity, name, outcome, reason, int(repeated or outcome == "duplicate")))
        if name and decision and result.rowcount and target is not None:
            db.execute("INSERT INTO web_target_decision VALUES(?,?,?,?,?)",
                       (request_id, identity, target_key(target, filters), *decision))
        if name and result.rowcount:
            evidence = {key: row[key] for key in EVIDENCE_FIELDS if row.get(key) is not None}
            captured_evidence[identity] = evidence
            if evidence:
                db.execute("INSERT INTO web_candidate_evidence VALUES(?,?,?)",
                           (request_id, identity, json.dumps(evidence, ensure_ascii=False)))
        if name and not result.rowcount:
            repeats += 1
            earlier = captured_evidence.get(identity)
            if earlier and not earlier.get("conflicting_metadata") and any(
                row.get(key) is not None and earlier[key] != row[key] for key in earlier
            ):
                earlier["conflicting_metadata"] = True
                db.execute("UPDATE web_candidate_evidence SET metadata=? WHERE request_id=? AND fingerprint=?",
                           (json.dumps(earlier, ensure_ascii=False), request_id, identity))
        if name and outcome == "pending":
            names.add(name)
    db.execute("INSERT INTO web_link_count VALUES(?,?,?)", (request_id, len(links), repeats))
    return names


def candidate_audit(path, target, filters, *, queued_names=None, catalog_evidence=None, connection=None):
    if not path.exists():
        return []
    with (nullcontext(connection) if connection is not None else closing(connect(path))) as db:
        decisions = db.execute("SELECT 1 FROM sqlite_master WHERE name='web_target_decision'").fetchone()
        key = target_key(target, filters)
        legacy = raw_target_key(target, filters)
        opposite = raw_target_key(target, {**(filters or {}), "check_rights": not target.verify_writing})
        saved = {}
        if decisions:
            for entry in db.execute("SELECT * FROM web_target_decision WHERE criteria IN (?,?,?)", (key, legacy, opposite)):
                fingerprint_key = (entry["request_id"], entry["fingerprint"])
                if fingerprint_key not in saved or entry["criteria"] == key:
                    saved[fingerprint_key] = (entry["category"], entry["reason"])
        evidence = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_candidate_evidence'").fetchone():
            for entry in db.execute("SELECT fingerprint,metadata FROM web_candidate_evidence ORDER BY request_id DESC"):
                evidence.setdefault(entry["fingerprint"], []).append(json.loads(entry["metadata"]))
        rows = db.execute("""WITH latest AS (
            SELECT *, row_number() OVER(PARTITION BY fingerprint ORDER BY request_id DESC) AS rank
            FROM web_candidate WHERE outcome NOT IN ('invalid_link','duplicate')
        ) SELECT * FROM latest WHERE rank=1 ORDER BY request_id DESC,fingerprint""")
        items = []
        order = {"candidate": 0, "review": 1, "irrelevant": 2, "rejected": 3}
        for row in rows:
            item = {"username": row["name"], "fingerprint": row["fingerprint"]}
            score = 0
            if row["outcome"] in {"channel", "bot_profile", "unavailable"}:
                category, reason = "rejected", row["reason"]
            elif row["outcome"] == "unknown":
                category, reason = "review", row["reason"]
            else:
                observations = evidence.get(row["fingerprint"], [])
                catalog_row = (catalog_evidence or {}).get(row["name"])
                if catalog_row:
                    observations = [catalog_row, *observations]
                decisions_for_name = [assess({**metadata, **item}, target, filters, public=True)
                                      for metadata in observations]
                previous = saved.get((row["request_id"], row["fingerprint"]))
                if previous:
                    decisions_for_name.append(previous)
                typed_group = any(meta.get("kind") in {"group", "supergroup", "chat"} for meta in observations)
                if not typed_group and any(explicit_channel(meta) for meta in observations):
                    category, reason = "rejected", "target_kind"
                elif catalog_row and decisions_for_name[0][0] == "rejected":
                    category, reason = decisions_for_name[0]
                elif decisions_for_name:
                    category, reason = min(decisions_for_name, key=lambda verdict: order[verdict[0]])
                else:
                    category, reason = assess(item, target, filters, public=True)
                if (queued_names is not None and row["name"]
                        and (row["name"] in queued_names or previous == ("review", "target_missing_evidence")
                             or (row["outcome"], row["reason"]) == ("target_review", "target_missing_evidence"))
                        and (category, reason) == ("review", "target_missing_evidence")):
                    category, reason = "candidate", "awaiting_telegram"
                if category == "candidate":
                    score = 3 if reason == "target_match" else 0
                    for metadata, (verdict, _) in zip(observations, decisions_for_name):
                        if verdict in {"candidate", "review"}:
                            score = max(score, (3 if verdict == "candidate" else 0)
                                        + 4 * (metadata.get("kind") in {"group", "supergroup", "chat"})
                                        + 2 * bool(metadata.get("language"))
                                        + int(metadata.get("members") is not None)
                                        + int(bool(metadata.get("description"))))
            items.append({**item, "request_id": row["request_id"], "audit_category": category, "audit_reason": reason,
                          "priority_score": score})
        return items


def observed_sources(path):
    sources = {}
    if path.exists():
        with closing(connect(path)) as db:
            for name, provider in db.execute("""SELECT DISTINCT lower(c.name),r.provider
                FROM web_candidate c JOIN request r ON r.id=c.request_id WHERE c.name IS NOT NULL"""):
                sources.setdefault(name, set()).add(provider)
    return sources


def diagnostics(path=WEB_DB, request_id=None, offset=0):
    with closing(connect(path)) as db:
        where = " WHERE request_id=?" if request_id is not None else ""
        args = (request_id,) if request_id is not None else ()
        found, repeated = db.execute("SELECT sum(found),coalesce(sum(repeated),0) FROM web_link_count" + where, args).fetchone()
        totals = dict(db.execute("SELECT outcome,count(DISTINCT fingerprint) FROM web_candidate" + where +
                                 " GROUP BY outcome", args))
        unique, duplicates = db.execute("""SELECT count(DISTINCT CASE WHEN outcome!='invalid_link' THEN fingerprint END),
            coalesce(sum(duplicate),0) FROM web_candidate""" + where, args).fetchone()
        details = [dict(row) for row in db.execute("""SELECT name, substr(fingerprint,1,12) AS ref,
                    outcome, reason, duplicate, added FROM web_candidate WHERE request_id=?
                    ORDER BY rowid LIMIT 100 OFFSET ?""", (request_id, offset))] if args else []
        added = db.execute("SELECT coalesce(sum(new_groups),0) FROM request" + (" WHERE id=?" if args else ""), args).fetchone()[0]
        historical = db.execute("""SELECT count(*) AS requests,coalesce(sum(count),0) AS observations FROM request
            WHERE status='ok' AND NOT EXISTS (SELECT 1 FROM web_link_count WHERE request_id=request.id)""" +
                                (" AND id=?" if args else ""), args).fetchone()
        return {"found_links": found, "unique_candidates": unique, "duplicates": duplicates + repeated,
                "outcomes": totals, "added": added, "items": details, "historical": dict(historical)}


def update_engine(db, provider, outcome, *, hours=24, remaining=None, until=None):
    db.execute("UPDATE engine SET status=?,retry_after=?,remaining_remote=? WHERE id=?",
               (outcome, until or (now() + timedelta(hours=hours)).isoformat(), remaining, provider))


def quota_reset(provider, at):
    if PROVIDERS[provider][2] == "total":
        return "9999-01-01T00:00:00+00:00"
    boundary = (at.replace(day=1) + timedelta(days=32)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return boundary.isoformat()


def retry_time(error, provider, at):
    if not isinstance(error, HTTPError):
        return None
    if error.code in (402, 432, 433):
        return quota_reset(provider, at)
    if error.code == 429:
        retry = (error.headers or {}).get("Retry-After", "")
        try:
            server = at + timedelta(seconds=int(retry)) if retry.isdecimal() else parsedate_to_datetime(retry)
            return max(server, at + timedelta(days=1)).isoformat()
        except (ValueError, TypeError, OverflowError):
            return None
    return None


def choices_for(provider, options):
    caps = provider_caps(options)
    if caps is not None and provider not in caps:
        return []
    planned = queries(options)
    if provider == "telediscover":
        return [value for value in planned if len(value.removeprefix("site:t.me ")) <= 80 and "/" not in value]
    if provider != "commoncrawl":
        return planned
    exact = list(dict.fromkeys(word.lower() for value in planned for word in value.split()[1:]
                              if USERNAME.fullmatch(word)))
    return exact if caps is not None else exact or ["telegram"]


def start_scan(db, options, at):
    deferred = {}
    failed = {}
    prior = current_scan(db, options)
    if prior:
        for provider, query in db.execute("""SELECT provider,query FROM scan_work
            WHERE scan_id=? AND state IN ('pending','preset_quota') ORDER BY position""", (prior["id"],)):
            deferred.setdefault(provider, []).append(query)
        for provider, query in db.execute("""SELECT provider,query FROM scan_work
            WHERE scan_id=? AND state='deferred_error'""", (prior["id"],)):
            failed.setdefault(provider, set()).add(query)
    scan = db.execute("INSERT INTO scan(started_at) VALUES(?)", (at.isoformat(),)).lastrowid
    db.execute("INSERT INTO scan_scope VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET scan_id=excluded.scan_id",
               (scope_key(db, options), scan))
    if prior:
        db.execute("DELETE FROM scan_work WHERE scan_id=?", (prior["id"],))
        db.execute("DELETE FROM scan WHERE id=?", (prior["id"],))
    cutoff = (at - timedelta(days=30)).isoformat()
    for (provider,) in db.execute("SELECT id FROM engine WHERE enabled=1 ORDER BY id"):
        expanding = provider in EXPANSION_PROVIDERS and options.get("target") is not None
        persistent = expanding or options.get("preset_id") is not None
        if persistent:
            recent = {terms(row[0]) for row in db.execute("""SELECT query FROM request WHERE provider=?
                AND status IN ('ok','reserved','interrupted')""", (provider,))}
        else:
            recent = {row[0] for row in db.execute(
                "SELECT query FROM request WHERE provider=? AND status='ok' AND at>?", (provider, cutoff),
            )}
        if provider == "commoncrawl":
            # A crawl archive contains a provider-specific index prefix.
            if persistent:
                recent = {terms(row[0].partition(" ")[2]) for row in db.execute(
                    "SELECT query FROM request WHERE provider=? AND status IN ('ok','reserved','interrupted')", (provider,)
                )}
            else:
                recent = {value.partition(" ")[2] for value in recent}
        planned = choices_for(provider, options)
        planned_keys = set(planned)
        retries = failed.get(provider, set())
        ordered = list(dict.fromkeys([*(query for query in deferred.get(provider, []) if expanding or query in planned_keys),
                                      *(query for query in planned if query not in retries), *planned]))
        if persistent:
            ordered = list(unique_phrases(ordered))
        query_key = terms if persistent else str
        db.executemany("INSERT INTO scan_work VALUES(?,?,?,?,?,NULL)",
                       ((scan, provider, index, value, "cached" if query_key(value) in recent else "pending")
                        for index, value in enumerate(ordered)))
    db.execute("UPDATE config SET next_at=NULL WHERE id=1")
    return scan


def refill_scan(db, scan_id, at, options, target):
    if target is None:
        return
    preset_id = options.get("preset_id")
    stop_words = [*target.stop_words, *options.get("target_filters", {}).get("stop_words", "").split(",")]
    for engine in db.execute("SELECT * FROM engine WHERE enabled=1 AND free_account=1 AND secret IS NOT NULL"):
        provider = engine["id"]
        if provider not in EXPANSION_PROVIDERS or provider not in target.providers:
            continue
        if engine["retry_after"] and engine["retry_after"] > at.isoformat():
            continue
        budget = min(EXPANSION_BATCH, free_balance(db, provider) or 0, engine["cap"] - usage(db, provider),
                     target.providers[provider] - preset_usage(db, provider, preset_id))
        if budget <= 0 or db.execute("""SELECT 1 FROM scan_work WHERE scan_id=? AND provider=?
                AND state IN ('pending','sending') LIMIT 1""", (scan_id, provider)).fetchone():
            continue
        work = db.execute("SELECT position,query FROM scan_work WHERE scan_id=? AND provider=?",
                          (scan_id, provider)).fetchall()
        seen = {terms(row["query"]) for row in work}
        scores = {}
        for row in db.execute("""SELECT r.query,r.new_groups,p.preset_id,
            (SELECT count(*) FROM confirmed_discovery d WHERE d.request_id=r.id) confirmed
            FROM request AS r
            LEFT JOIN web_request_preset AS p ON p.request_id=r.id WHERE r.provider=?""", (provider,)):
            key = terms(row["query"])
            seen.add(key)
            if row["preset_id"] == preset_id:
                confirmed, provisional = scores.get(key, (0, 0))
                scores[key] = confirmed + row["confirmed"], provisional + row["new_groups"]
        seeds = sorted(unique_phrases(queries(options)),
                       key=lambda query: scores.get(terms(query), (0, 0)), reverse=True)
        position = max((row["position"] for row in work), default=-1) + 1
        additions = []
        for phrase in itertools.chain.from_iterable(variants(seed, target) for seed in seeds):
            phrase = " ".join(phrase.split())[:320].rstrip()
            query = "site:t.me " + phrase
            key = terms(query)
            if (key in seen or redundant_country_suffix(phrase, target.countries)
                    or any(has_term(terms(phrase), word) for word in stop_words)):
                continue
            seen.add(key)
            additions.append((scan_id, provider, position + len(additions), query))
            if len(additions) == budget:
                break
        db.executemany("INSERT INTO scan_work VALUES(?,?,?,?,'pending',NULL)", additions)


def refresh_tavily(path=WEB_DB, available=tavily_available):
    with closing(connect(path)) as db:
        value, current, retry_after = db.execute("SELECT secret,status,retry_after FROM engine WHERE id='tavily'").fetchone()
        if not value:
            raise ValueError("Додайте ключ Tavily")
        if current == "rate_limited" and retry_after and retry_after > now().isoformat():
            raise ValueError("Tavily обмежив частоту. Наступна дозволена спроба відображається в панелі")
        key = protect(value, decrypt=True).decode()
        try:
            balance = free_balance(db, "tavily")
            remaining = available(key, allow_null_paygo=True) if balance is not None else available(key)
        except QuotaError as error:
            with db:
                db.execute("UPDATE engine SET status='quota',remaining_remote=0,retry_after=? WHERE id='tavily' AND secret=?",
                           ((now() + timedelta(days=1)).isoformat(), value))
            raise error
        with db:
            db.execute("UPDATE engine SET status='ready',remaining_remote=?,retry_after=NULL WHERE id='tavily' AND secret=?",
                       (remaining, value))


def engine_tick(path, catalog, row, scan_id, at, options, selected, target, caps, preset_id, urls, archive, available):
    with closing(connect(path)) as db:
        provider = row["id"]
        if provider not in KEYLESS and (not row["free_account"] or not row["secret"]):
            return
        if caps is not None and provider not in caps:
            return
        if db.execute("SELECT state FROM config").fetchone()[0] != "running":
            return
        work = db.execute("""SELECT position,query,state FROM scan_work WHERE scan_id=? AND provider=?
            AND state IN ('pending','sending') ORDER BY position LIMIT 1""", (scan_id, provider)).fetchone()
        if not work or work["state"] == "sending" or row["retry_after"] and row["retry_after"] > at.isoformat():
            return
        if provider not in KEYLESS and not free_balance(db, provider):
            with db:
                db.execute("UPDATE engine SET status='free_credit_required' WHERE id=? AND secret IS ?",
                           (provider, row["secret"]))
            return
        if provider == "commoncrawl" and db.execute("""SELECT count(*) FROM request
                WHERE provider=? AND cycle=? AND status='gateway_timeout'
                AND (query=? OR substr(query,instr(query,' ')+1)=?)""",
                (provider, cycle(provider), work["query"], work["query"])).fetchone()[0] >= 3:
            with db:
                db.execute("UPDATE scan_work SET state='retry_exhausted' WHERE scan_id=? AND provider=? AND position=?",
                           (scan_id, provider, work["position"]))
            return
        if usage(db, provider) >= row["cap"]:
            with db:
                update_engine(db, provider, "local_quota", until=quota_reset(provider, at))
            return
        if caps is not None and preset_usage(db, provider, preset_id) >= caps[provider]:
            with db:
                db.execute("UPDATE scan_work SET state='preset_quota' WHERE scan_id=? AND provider=? AND state='pending'",
                           (scan_id, provider))
            return
        request_id, remaining = None, None
        try:
            query = work["query"] if provider != "commoncrawl" else archive() + " " + work["query"]
            key = protect(row["secret"], decrypt=True).decode() if row["secret"] else ""
            if provider == "tavily":
                remaining = available(key, allow_null_paygo=True)
            elif provider == "serper":
                remaining = serper_available(key)
            with db:
                db.execute("BEGIN IMMEDIATE")
                live = db.execute("SELECT enabled,cap,secret,free_account FROM engine WHERE id=?", (provider,)).fetchone()
                active = db.execute("SELECT 1 FROM config WHERE state='running' AND options=?", (selected,)).fetchone()
                if (not active or not live["enabled"] or live["secret"] != row["secret"] or usage(db, provider) >= live["cap"]
                        or (provider not in KEYLESS and not live["free_account"])
                        or caps is not None and preset_usage(db, provider, preset_id) >= caps[provider]):
                    return
                if provider not in KEYLESS and not free_balance(db, provider):
                    return
                claimed = db.execute("""UPDATE scan_work SET state='sending' WHERE scan_id=? AND provider=?
                    AND position=? AND state='pending'""", (scan_id, provider, work["position"]))
                if not claimed.rowcount:
                    return
                if provider not in KEYLESS:
                    db.execute("UPDATE free_credit SET remaining=remaining-1 WHERE provider=?", (provider,))
                request_id = db.execute("INSERT INTO request(provider,query,at,cycle,status) VALUES(?,?,?,?,?)",
                                        (provider, query, at.isoformat(), cycle(provider), "reserved")).lastrowid
                if preset_id is not None:
                    db.execute("INSERT INTO web_request_preset VALUES(?,?)", (request_id, preset_id))
                db.execute("UPDATE scan_work SET request_id=? WHERE scan_id=? AND provider=? AND position=?",
                           (request_id, scan_id, provider, work["position"]))
            links = urls(provider, query, key)
            names = set(filter(None, (username(link["url"] if isinstance(link, dict) else link, allow_bot=True) for link in links)))
            existing = known_candidates(catalog, names, at)
            with db:
                db.execute("UPDATE request SET status='ok',count=? WHERE id=?", (len(names), request_id))
                db.execute("UPDATE scan_work SET state='done' WHERE request_id=?", (request_id,))
                candidates = capture(db, request_id, links, existing, target=target, filters=options.get("target_filters", {}))
                db.executemany("INSERT OR IGNORE INTO pending(request_id,username) VALUES(?,?)",
                               ((request_id, name) for name in sorted(candidates)))
                next_request = (now() + timedelta(minutes=1)).isoformat() if provider == "telediscover" else None
                recent = db.execute("""SELECT r.count FROM request r JOIN web_request_preset p ON p.request_id=r.id
                    WHERE p.preset_id=? AND r.provider=? AND r.status='ok' ORDER BY r.id DESC LIMIT 12""",
                                    (preset_id, provider)).fetchall() if preset_id and not names else []
                cooled_down = len(recent) == 12 and not any(item[0] for item in recent)
                if cooled_down:
                    next_request = (now() + timedelta(hours=24)).isoformat()
                db.execute("UPDATE engine SET status=?,retry_after=?,remaining_remote=? WHERE id=? AND secret IS ?",
                           ("low_yield" if cooled_down else "ready", next_request,
                            remaining - 1 if remaining is not None else None, provider, row["secret"]))
        except Exception as error:
            http = error.code if isinstance(error, HTTPError) else None
            outcome = ("rate_limited" if http == 429 else "quota"
                       if isinstance(error, QuotaError) or http in (402, 432, 433) else
                       "auth_error" if http in (401, 403) and provider not in KEYLESS else "error")
            gateway_timeout = provider == "commoncrawl" and http == 504
            recorded_error = ("gateway_timeout" if gateway_timeout or isinstance(error, TimeoutError) else
                              "network_error" if isinstance(error, URLError) and not isinstance(error, HTTPError)
                              else outcome)
            with db:
                current = db.execute("SELECT secret FROM engine WHERE id=?", (provider,)).fetchone()
                if current["secret"] == row["secret"]:
                    update_engine(db, provider, outcome,
                                  hours=24 if outcome in ("quota", "rate_limited") or http in (401, 403) else 1,
                                  remaining=0 if outcome == "quota" else None,
                                  until="9999-01-01T00:00:00+00:00" if outcome == "auth_error" else retry_time(error, provider, at))
                if request_id:
                    db.execute("UPDATE request SET status=? WHERE id=?",
                               (recorded_error, request_id))
                    db.execute("UPDATE scan_work SET state=?,request_id=NULL WHERE request_id=?",
                               ("deferred_error" if outcome == "error" else "pending", request_id))
                elif gateway_timeout:
                    request_id = db.execute("INSERT INTO request(provider,query,at,cycle,status) VALUES(?,?,?,?,?)",
                                            (provider, work["query"], at.isoformat(), cycle(provider), "gateway_timeout")).lastrowid
                    if preset_id is not None:
                        db.execute("INSERT INTO web_request_preset VALUES(?,?)", (request_id, preset_id))
                    db.execute("UPDATE scan_work SET state='deferred_error' WHERE scan_id=? AND provider=? AND position=?",
                               (scan_id, provider, work["position"]))

def tick(path=WEB_DB, catalog=CATALOG, *, urls=query_results, archive=current_archive, available=tavily_available, parallel=False):
    """Perform at most one request per enabled provider per worker heartbeat."""
    with closing(connect(path)) as db:
        if db.execute("SELECT state FROM config").fetchone()[0] != "running":
            return
        at = now()
        with db:
            db.execute("BEGIN IMMEDIATE")
            config = db.execute("SELECT * FROM config").fetchone()
            if config["state"] != "running":
                return
            options = json.loads(config["options"])
            scan = current_scan(db, options)
            if scan and scan["completed_at"] and config["next_at"] and config["next_at"] > at.isoformat():
                return
            target = TargetCriteria.model_validate(options["target"]) if options.get("target") is not None else None
            caps = provider_caps(options)
            preset_id = options.get("preset_id")
            scan_id = scan["id"] if scan and not scan["completed_at"] else start_scan(db, options, at)
            refill_scan(db, scan_id, at, options, target)
        jobs = db.execute("SELECT * FROM engine WHERE enabled=1 ORDER BY id").fetchall()
        def execute(row):
            engine_tick(path, catalog, row, scan_id, at, options, config["options"], target, caps, preset_id,
                        urls, archive, available)
        if parallel and len(jobs) > 1:
            with ThreadPoolExecutor(max_workers=min(len(jobs), 6)) as pool:
                for _ in pool.map(execute, jobs):
                    pass
        else:
            for row in jobs:
                execute(row)
        with db:
            db.execute("BEGIN IMMEDIATE")
            finished = now()
            if db.execute("SELECT 1 FROM config WHERE state='running' AND options=?", (config["options"],)).fetchone():
                active_scan = current_scan(db, options)
                if active_scan and active_scan["id"] == scan_id and not active_scan["completed_at"]:
                    refill_scan(db, scan_id, finished, options, target)
            if db.execute("""UPDATE scan SET completed_at=? WHERE id=? AND completed_at IS NULL AND NOT EXISTS(
                    SELECT 1 FROM scan_work AS work JOIN engine ON engine.id=work.provider
                    WHERE work.scan_id=? AND (work.state='sending' OR
                        (work.state='pending' AND engine.enabled AND engine.status NOT IN ('quota','local_quota','auth_error','free_credit_required')
                         AND NOT (engine.status IN ('error','rate_limited') AND coalesce(engine.retry_after,'')>?))))""",
                          (finished.isoformat(), scan_id, scan_id, finished.isoformat())).rowcount:
                live_options = json.loads(db.execute("SELECT options FROM config WHERE id=1").fetchone()[0])
                refresh_schedule(db, live_options)

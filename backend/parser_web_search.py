import ctypes
import csv
import hashlib
import itertools
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError

from parser_catalog import CATALOG, lookup_usernames
from parser_source_registry import now
from parser_web_providers import KEYLESS, PROVIDERS, USERNAME, QuotaError, current_archive, query_urls, tavily_available, username

WEB_DB = CATALOG.with_name("parser_v3_web.db")
SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL DEFAULT 'stopped',
    options TEXT NOT NULL DEFAULT '{}', next_at TEXT, run_id INTEGER
);
INSERT OR IGNORE INTO config(id) VALUES (1);
CREATE TABLE IF NOT EXISTS engine (
    id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, secret BLOB, cap INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'ready', retry_after TEXT, remaining_remote INTEGER
);
CREATE TABLE IF NOT EXISTS request (
    id INTEGER PRIMARY KEY, provider TEXT NOT NULL, query TEXT NOT NULL, at TEXT NOT NULL,
    cycle TEXT NOT NULL, status TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0, new_groups INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS request_cycle ON request(provider,cycle);
CREATE INDEX IF NOT EXISTS request_query ON request(provider,query,at);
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
CREATE TABLE IF NOT EXISTS web_candidate (
    request_id INTEGER NOT NULL, fingerprint TEXT NOT NULL, name TEXT, outcome TEXT NOT NULL,
    reason TEXT NOT NULL, duplicate INTEGER NOT NULL DEFAULT 0, added INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(request_id,fingerprint)
);
CREATE INDEX IF NOT EXISTS web_candidate_identity ON web_candidate(fingerprint);
CREATE TABLE IF NOT EXISTS web_identity (
    fingerprint TEXT PRIMARY KEY, telegram_id INTEGER, checked_at TEXT NOT NULL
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
        db.executescript(SCHEMA)
        with db:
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
            if (not db.execute("SELECT 1 FROM scan").fetchone()
                    and db.execute("SELECT 1 FROM engine WHERE enabled=1 LIMIT 1").fetchone()):
                options = json.loads(db.execute("SELECT options FROM config").fetchone()[0])
                start_scan(db, options, now())


def queries(options):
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


def status(path=WEB_DB):
    with closing(connect(path)) as db:
        config = dict(db.execute("SELECT * FROM config").fetchone())
        config["options"] = json.loads(config["options"])
        engines = []
        for row in db.execute("SELECT * FROM engine ORDER BY id"):
            name, maximum, period, terms = PROVIDERS[row["id"]]
            used = usage(db, row["id"])
            remaining = max(0, row["cap"] - used)
            if row["status"] == "quota" and row["retry_after"] and row["retry_after"] > now().isoformat():
                remaining = 0
            elif row["id"] == "tavily" and row["remaining_remote"] is not None:
                remaining = min(remaining, max(0, row["remaining_remote"]))
            new = db.execute("SELECT coalesce(sum(new_groups),0) FROM request WHERE provider=?", (row["id"],)).fetchone()[0]
            engines.append({"id": row["id"], "name": name, "maximum": maximum, "period": period, "terms": terms,
                            "enabled": bool(row["enabled"]), "has_key": row["secret"] is not None, "cap": row["cap"],
                            "used": used, "remaining": remaining, "status": row["status"], "new_groups": new})
        scan = db.execute("SELECT * FROM scan ORDER BY id DESC LIMIT 1").fetchone()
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
                                 "remaining": totals.get("pending", 0) + totals.get("sending", 0),
                                 "current": current[0].removeprefix("site:t.me ") if current else None}
            else:
                planned = choices_for(key, config["options"])
                progress[key] = {"processed": 0, "cached": 0, "interrupted": 0,
                                 "remaining": len(planned), "current": planned[0].removeprefix("site:t.me ") if planned else None}
            engine["retry_after"] = db.execute("SELECT retry_after FROM engine WHERE id=?", (key,)).fetchone()[0]
        return {**config, "engines": engines, "progress": progress,
                "cycle_active": bool(scan and not scan["completed_at"]),
                "pending": db.execute("SELECT count(DISTINCT username) FROM pending").fetchone()[0]}


def reset_schedule(db):
    db.execute("DELETE FROM scan_work")
    db.execute("DELETE FROM scan")
    db.execute("UPDATE config SET next_at=NULL WHERE id=1")


def configure(options, path=WEB_DB):
    with closing(connect(path)) as db, db:
        prior = json.loads(db.execute("SELECT options FROM config").fetchone()[0])
        db.execute("UPDATE config SET options=? WHERE id=1", (json.dumps(options, ensure_ascii=False),))
        if queries(prior) != queries(options):
            reset_schedule(db)
        elif prior.get("minutes", 60) != options.get("minutes", 60):
            scan = db.execute("SELECT completed_at FROM scan ORDER BY id DESC LIMIT 1").fetchone()
            if scan and scan[0]:
                db.execute("UPDATE config SET next_at=? WHERE id=1",
                           ((datetime.fromisoformat(scan[0]) + timedelta(minutes=options.get("minutes", 60))).isoformat(),))


def engine_config(provider, enabled, cap, key, remove, free_account, path=WEB_DB):
    with closing(connect(path)) as db, db:
        row = db.execute("SELECT secret,enabled FROM engine WHERE id=?", (provider,)).fetchone()
        if key and not free_account:
            raise ValueError("Підтвердьте безкоштовний акаунт без способу оплати й автоматичних поповнень")
        secret = None if remove else protect(key.encode()) if key else row["secret"]
        if enabled and provider not in KEYLESS and (not secret or not free_account):
            raise ValueError("Потрібні ключ та підтвердження безкоштовного режиму")
        db.execute("UPDATE engine SET enabled=?,cap=?,secret=?,status='ready',retry_after=NULL,remaining_remote=NULL WHERE id=?",
                   (int(enabled and not remove), cap, secret, provider))
        if bool(row["enabled"]) != bool(enabled and not remove):
            reset_schedule(db)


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
    if db.execute("SELECT 1 FROM web_identity WHERE fingerprint=? AND checked_at>=?",
                  (fingerprint(name), (at - timedelta(days=7)).isoformat())).fetchone():
        return "recent_telegram_verification"
    return None


def capture(db, request_id, links, known):
    names = set()
    repeats = 0
    for link in links:
        name = username(link, allow_bot=True)
        identity = fingerprint(name or str(link))
        if name:
            duplicate_reason = known.get(name) or queued_duplicate(db, name, now())
            outcome, reason = ("duplicate", duplicate_reason) if duplicate_reason else ("pending", "awaiting_telegram")
            repeated = bool(db.execute("""SELECT 1 FROM web_candidate WHERE fingerprint=? AND outcome!='invalid_link'
                                          LIMIT 1""", (identity,)).fetchone())
        else:
            outcome, reason, repeated = "invalid_link", "url_not_public_telegram_username", False
        result = db.execute("INSERT OR IGNORE INTO web_candidate VALUES(?,?,?,?,?,?,0)",
                            (request_id, identity, name, outcome, reason, int(repeated or outcome == "duplicate")))
        if name and not result.rowcount:
            repeats += 1
        if name and outcome == "pending":
            names.add(name)
    db.execute("INSERT INTO web_link_count VALUES(?,?,?)", (request_id, len(links), repeats))
    return names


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
    planned = queries(options)
    if provider != "commoncrawl":
        return planned
    return list(dict.fromkeys(word.lower() for value in planned for word in value.split()[1:]
                              if USERNAME.fullmatch(word))) or ["telegram"]


def start_scan(db, options, at):
    deferred = {}
    for provider, query in db.execute("SELECT provider,query FROM scan_work WHERE state='pending' ORDER BY position"):
        deferred.setdefault(provider, []).append(query)
    db.execute("DELETE FROM scan_work")
    db.execute("DELETE FROM scan")
    scan = db.execute("INSERT INTO scan(started_at) VALUES(?)", (at.isoformat(),)).lastrowid
    cutoff = (at - timedelta(days=30)).isoformat()
    for (provider,) in db.execute("SELECT id FROM engine WHERE enabled=1 ORDER BY id"):
        recent = {row[0] for row in db.execute(
            "SELECT query FROM request WHERE provider=? AND status='ok' AND at>?", (provider, cutoff),
        )}
        if provider == "commoncrawl":
            recent = {value.partition(" ")[2] for value in recent}
        planned = choices_for(provider, options)
        planned_keys = set(planned)
        ordered = dict.fromkeys([*(query for query in deferred.get(provider, []) if query in planned_keys), *planned])
        db.executemany("INSERT INTO scan_work VALUES(?,?,?,?,?,NULL)",
                       ((scan, provider, index, value, "cached" if value in recent else "pending")
                        for index, value in enumerate(ordered)))
    db.execute("UPDATE config SET next_at=NULL WHERE id=1")
    return scan


def refresh_tavily(path=WEB_DB, available=tavily_available):
    with closing(connect(path)) as db:
        value, current, retry_after = db.execute("SELECT secret,status,retry_after FROM engine WHERE id='tavily'").fetchone()
        if not value:
            raise ValueError("Додайте ключ Tavily")
        if current == "rate_limited" and retry_after and retry_after > now().isoformat():
            raise ValueError("Tavily обмежив частоту. Наступна дозволена спроба відображається в панелі")
        key = protect(value, decrypt=True).decode()
        try:
            remaining = available(key)
        except QuotaError as error:
            with db:
                db.execute("UPDATE engine SET status='quota',remaining_remote=0,retry_after=? WHERE id='tavily' AND secret=?",
                           ((now() + timedelta(days=1)).isoformat(), value))
            raise error
        with db:
            db.execute("UPDATE engine SET status='ready',remaining_remote=?,retry_after=NULL WHERE id='tavily' AND secret=?",
                       (remaining, value))


def tick(path=WEB_DB, catalog=CATALOG, *, urls=query_urls, archive=current_archive, available=tavily_available):
    """Perform at most one request per enabled provider per worker heartbeat."""
    with closing(connect(path)) as db:
        at = now()
        with db:
            db.execute("BEGIN IMMEDIATE")
            config = db.execute("SELECT * FROM config").fetchone()
            if config["state"] != "running":
                return
            scan = db.execute("SELECT * FROM scan ORDER BY id DESC LIMIT 1").fetchone()
            if scan and scan["completed_at"] and config["next_at"] and config["next_at"] > at.isoformat():
                return
            options = json.loads(config["options"])
            scan_id = scan["id"] if scan and not scan["completed_at"] else start_scan(db, options, at)
            db.execute("""UPDATE web_candidate SET outcome='verification_error',reason='verification_expired',name=NULL
                WHERE outcome='pending' AND EXISTS (SELECT 1 FROM pending p JOIN request r ON r.id=p.request_id
                WHERE p.request_id=web_candidate.request_id AND p.username=web_candidate.name AND p.run_id IS NULL AND r.at<?)""",
                       ((at - timedelta(days=30)).isoformat(),))
            db.execute("DELETE FROM pending WHERE run_id IS NULL AND request_id IN (SELECT id FROM request WHERE at<?)",
                       ((at - timedelta(days=30)).isoformat(),))
        for row in db.execute("SELECT * FROM engine WHERE enabled=1 ORDER BY id").fetchall():
            provider = row["id"]
            if db.execute("SELECT state FROM config").fetchone()[0] != "running":
                return
            work = db.execute("""SELECT position,query,state FROM scan_work WHERE scan_id=? AND provider=?
                AND state IN ('pending','sending') ORDER BY position LIMIT 1""", (scan_id, provider)).fetchone()
            if not work or work["state"] == "sending" or row["retry_after"] and row["retry_after"] > at.isoformat():
                continue
            if usage(db, provider) >= row["cap"]:
                with db:
                    update_engine(db, provider, "quota", remaining=0, until=quota_reset(provider, at))
                continue
            request_id, remaining = None, None
            try:
                query = work["query"] if provider != "commoncrawl" else archive() + " " + work["query"]
                key = protect(row["secret"], decrypt=True).decode() if row["secret"] else ""
                if provider == "tavily":
                    remaining = available(key)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    live = db.execute("SELECT enabled,cap,secret FROM engine WHERE id=?", (provider,)).fetchone()
                    active = db.execute("SELECT state FROM config").fetchone()[0] == "running"
                    if not active or not live["enabled"] or live["secret"] != row["secret"] or usage(db, provider) >= live["cap"]:
                        continue
                    claimed = db.execute("""UPDATE scan_work SET state='sending' WHERE scan_id=? AND provider=?
                        AND position=? AND state='pending'""", (scan_id, provider, work["position"]))
                    if not claimed.rowcount:
                        continue
                    request_id = db.execute("INSERT INTO request(provider,query,at,cycle,status) VALUES(?,?,?,?,?)",
                                            (provider, query, at.isoformat(), cycle(provider), "reserved")).lastrowid
                    db.execute("UPDATE scan_work SET request_id=? WHERE scan_id=? AND provider=? AND position=?",
                               (request_id, scan_id, provider, work["position"]))
                links = urls(provider, query, key)
                names = set(filter(None, (username(link, allow_bot=True) for link in links)))
                existing = known_candidates(catalog, names, at)
                with db:
                    db.execute("UPDATE request SET status='ok',count=? WHERE id=?", (len(names), request_id))
                    db.execute("UPDATE scan_work SET state='done' WHERE request_id=?", (request_id,))
                    candidates = capture(db, request_id, links, existing)
                    db.executemany("INSERT OR IGNORE INTO pending(request_id,username) VALUES(?,?)",
                                   ((request_id, name) for name in sorted(candidates)))
                    db.execute("UPDATE engine SET status='ready',retry_after=NULL,remaining_remote=? WHERE id=? AND secret IS ?",
                               (remaining - 1 if remaining is not None else None, provider, row["secret"]))
            except Exception as error:
                http = error.code if isinstance(error, HTTPError) else None
                outcome = ("rate_limited" if http == 429 else "quota"
                           if isinstance(error, QuotaError) or http in (402, 432, 433) else "error")
                with db:
                    current = db.execute("SELECT secret FROM engine WHERE id=?", (provider,)).fetchone()
                    if current["secret"] == row["secret"]:
                        update_engine(db, provider, outcome,
                                      hours=24 if outcome in ("quota", "rate_limited") or http in (401, 403) else 1,
                                      remaining=0 if outcome == "quota" else None, until=retry_time(error, provider, at))
                    if request_id:
                        db.execute("UPDATE request SET status=? WHERE id=?", (outcome, request_id))
                        db.execute("UPDATE scan_work SET state='pending',request_id=NULL WHERE request_id=?", (request_id,))
        with db:
            db.execute("BEGIN IMMEDIATE")
            finished = now()
            if db.execute("""UPDATE scan SET completed_at=? WHERE id=? AND completed_at IS NULL AND NOT EXISTS(
                    SELECT 1 FROM scan_work AS work JOIN engine ON engine.id=work.provider
                    WHERE work.scan_id=? AND (work.state='sending' OR
                        (work.state='pending' AND engine.status!='quota')))""",
                          (finished.isoformat(), scan_id, scan_id)).rowcount:
                minutes = json.loads(db.execute("SELECT options FROM config").fetchone()[0]).get("minutes", 60)
                db.execute("UPDATE config SET next_at=? WHERE id=1",
                           ((finished + timedelta(minutes=minutes)).isoformat(),))

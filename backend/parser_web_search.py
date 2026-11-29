import ctypes
import csv
import itertools
import json
import re
import sqlite3
from contextlib import closing
from datetime import timedelta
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


def queries(options):
    def items(key):
        values = options.get(key, "").removeprefix("\ufeff").splitlines()
        if key == "keywords":
            values = [first[0] for line in values if (first := next(csv.reader([line], delimiter=";" if ";" in line else ","), []))]
            if values and values[0].strip().casefold() in {"keyword", "keywords", "ключове слово", "ключові слова"}:
                values = values[1:]
        return list(dict.fromkeys(line.strip()[:100] for line in values if line.strip()))[:120]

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
        return {**config, "engines": engines, "pending": db.execute("SELECT count(DISTINCT username) FROM pending").fetchone()[0]}


def configure(options, path=WEB_DB):
    with closing(connect(path)) as db, db:
        db.execute("UPDATE config SET options=?,next_at=NULL WHERE id=1", (json.dumps(options, ensure_ascii=False),))


def engine_config(provider, enabled, cap, key, remove, free_account, path=WEB_DB):
    with closing(connect(path)) as db, db:
        row = db.execute("SELECT secret FROM engine WHERE id=?", (provider,)).fetchone()
        if key and not free_account:
            raise ValueError("Підтвердьте безкоштовний акаунт без способу оплати й автоматичних поповнень")
        secret = None if remove else protect(key.encode()) if key else row["secret"]
        if enabled and provider not in KEYLESS and (not secret or not free_account):
            raise ValueError("Потрібні ключ та підтвердження безкоштовного режиму")
        db.execute("UPDATE engine SET enabled=?,cap=?,secret=?,status='ready',retry_after=NULL,remaining_remote=NULL WHERE id=?",
                   (int(enabled and not remove), cap, secret, provider))


def control(mode, path=WEB_DB):
    with closing(connect(path)) as db, db:
        db.execute("UPDATE config SET state=?,next_at=NULL WHERE id=1", (mode,))


def history(path=WEB_DB, offset=0):
    with closing(connect(path)) as db:
        return [dict(row) for row in db.execute("SELECT * FROM request ORDER BY id DESC LIMIT 25 OFFSET ?", (offset,))]


def update_engine(db, provider, outcome, *, hours=24, remaining=None, until=None):
    db.execute("UPDATE engine SET status=?,retry_after=?,remaining_remote=? WHERE id=?",
               (outcome, until or (now() + timedelta(hours=hours)).isoformat(), remaining, provider))


def retry_time(error, provider, at):
    if not isinstance(error, HTTPError):
        return None
    if error.code in (402, 432, 433):
        if PROVIDERS[provider][2] == "total":
            return "9999-01-01T00:00:00+00:00"
        boundary = (at.replace(day=1) + timedelta(days=32)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return boundary.isoformat()
    if error.code == 429:
        retry = (error.headers or {}).get("Retry-After", "")
        try:
            server = at + timedelta(seconds=int(retry)) if retry.isdecimal() else parsedate_to_datetime(retry)
            return max(server, at + timedelta(days=1)).isoformat()
        except (ValueError, TypeError, OverflowError):
            return None
    return None


def tick(path=WEB_DB, catalog=CATALOG, *, urls=query_urls, archive=current_archive, available=tavily_available):
    with closing(connect(path)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            config = db.execute("SELECT * FROM config").fetchone()
            at = now()
            if config["state"] != "running" or config["next_at"] and config["next_at"] > at.isoformat():
                return
            options = json.loads(config["options"])
            db.execute("DELETE FROM pending WHERE run_id IS NULL AND request_id IN (SELECT id FROM request WHERE at<?)",
                       ((at - timedelta(days=30)).isoformat(),))
            db.execute("UPDATE config SET next_at=? WHERE id=1",
                       ((at + timedelta(minutes=options.get("minutes", 60))).isoformat(),))
        for row in db.execute("SELECT * FROM engine WHERE enabled=1").fetchall():
            provider = row["id"]
            if db.execute("SELECT state FROM config").fetchone()[0] != "running":
                return
            if row["retry_after"] and row["retry_after"] > at.isoformat():
                continue
            if usage(db, provider) >= row["cap"]:
                with db:
                    update_engine(db, provider, "quota", remaining=0)
                continue
            request_id, remaining = None, None
            try:
                choices = queries(options)
                if provider == "commoncrawl":
                    names = list(dict.fromkeys(word.lower() for value in choices for word in value.split()[1:]
                                               if USERNAME.fullmatch(word))) or ["telegram"]
                    edition = archive()
                    choices = [edition + " " + name for name in names]
                recent = {item[0] for item in db.execute("""SELECT query FROM request WHERE provider=?
                    AND (status='ok' AND at>? OR at>?)""",
                    (provider, (at - timedelta(days=30)).isoformat(), (at - timedelta(hours=1)).isoformat()))}
                query = next((value for value in choices if value not in recent), None)
                if not query:
                    continue
                key = protect(row["secret"], decrypt=True).decode() if row["secret"] else ""
                if provider == "tavily":
                    remaining = available(key)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    live = db.execute("SELECT enabled,cap,secret FROM engine WHERE id=?", (provider,)).fetchone()
                    if (db.execute("SELECT state FROM config").fetchone()[0] != "running" or not live["enabled"]
                            or live["secret"] != row["secret"] or usage(db, provider) >= live["cap"]):
                        continue
                    request_id = db.execute("INSERT INTO request(provider,query,at,cycle,status) VALUES(?,?,?,?,?)",
                                            (provider, query, at.isoformat(), cycle(provider), "reserved")).lastrowid
                links = urls(provider, query, key)
                names = set(filter(None, map(username, links)))
                existing = lookup_usernames(catalog, names)
                with db:
                    db.execute("UPDATE request SET status='ok',count=? WHERE id=?", (len(names), request_id))
                    db.executemany("INSERT OR IGNORE INTO pending(request_id,username) VALUES(?,?)",
                                   ((request_id, name) for name in sorted(names - existing.keys())))
                    # A single candidate is resolved even if several engines returned the same username in this slot.
                    db.execute("UPDATE engine SET status='ready',retry_after=NULL,remaining_remote=? WHERE id=?",
                               (remaining - 1 if remaining is not None else None, provider))
            except Exception as error:
                http = error.code if isinstance(error, HTTPError) else None
                outcome = "quota" if isinstance(error, QuotaError) or http in (402, 429, 432, 433) else "error"
                with db:
                    update_engine(db, provider, outcome, hours=24 if outcome == "quota" or http in (401, 403) else 1,
                                  remaining=0 if outcome == "quota" else None, until=retry_time(error, provider, at))
                    if request_id:
                        db.execute("UPDATE request SET status=? WHERE id=?", (outcome, request_id))

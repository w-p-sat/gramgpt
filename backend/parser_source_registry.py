import csv
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError

from parser_catalog import CATALOG, LICENSES, USERNAME, file_rows, import_rows, source_details, statistics
from parser_catalog_sources import refresh_tgsonar
from parser_source_providers import ADAPTERS, LICENSE_NAMES, PROVIDERS, allowed_url, get_json, public_open, zenodo_files

REGISTRY = CATALOG.with_name("parser_v3_sources.db")
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL DEFAULT 'stopped',
    query TEXT NOT NULL DEFAULT 'Telegram groups',
    providers TEXT NOT NULL DEFAULT '["github","huggingface","zenodo","kaggle","wikimedia"]',
    minutes INTEGER NOT NULL DEFAULT 1440, next_at TEXT, lease_until TEXT,
    verification_account INTEGER, verify_after TEXT, verification_offset INTEGER NOT NULL DEFAULT 0,
    verification_link_offset INTEGER NOT NULL DEFAULT 0, auto_licensed INTEGER NOT NULL DEFAULT 0,
    verification_run INTEGER
);
INSERT OR IGNORE INTO settings(id) VALUES (1);
CREATE TABLE IF NOT EXISTS provider (
    id TEXT PRIMARY KEY, cursor TEXT NOT NULL DEFAULT '', next_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending', blocked_until TEXT
);
CREATE TABLE IF NOT EXISTS source (
    id INTEGER PRIMARY KEY, provider TEXT NOT NULL, title TEXT NOT NULL, page TEXT NOT NULL, file TEXT NOT NULL,
    format TEXT NOT NULL, username TEXT NOT NULL DEFAULT '', declared_license TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'review', license TEXT, attribution TEXT, evidence TEXT,
    found_at TEXT NOT NULL, next_at TEXT, scanned_at TEXT, new_groups INTEGER NOT NULL DEFAULT 0,
    scanned_rows INTEGER NOT NULL DEFAULT 0, scans INTEGER NOT NULL DEFAULT 0, automatic INTEGER NOT NULL DEFAULT 0,
    UNIQUE(provider,page,file,username)
);
CREATE TABLE IF NOT EXISTS event (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, source_id INTEGER, provider TEXT,
    action TEXT NOT NULL, details TEXT
);
CREATE INDEX IF NOT EXISTS source_due ON source(state, next_at);
INSERT OR IGNORE INTO source(provider,title,page,file,format,declared_license,state,license,attribution,evidence,found_at)
VALUES ('tgsonar','TGSonar','https://tgsonar.com/en/ai/','https://tgsonar.com/ai/entities.json','.json',
        'CC BY 4.0','approved','CC-BY-4.0','tgsonar.com','https://tgsonar.com/en/ai/', '2026-11-29');
"""


def now():
    return datetime.now(timezone.utc)


def connect(path=REGISTRY):
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    return db


def init(path=REGISTRY):
    with closing(connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL").fetchone()
        db.executescript(SCHEMA)
        with db:
            db.executemany("INSERT OR IGNORE INTO provider(id) VALUES (?)", ((name,) for name in PROVIDERS))
            for row in db.execute("SELECT id,provider,file,username,format,declared_license FROM source WHERE state='review'").fetchall():
                if source_kind(row["provider"], row["file"], row["username"], row["format"], row["declared_license"]) == "telegram_reference":
                    db.execute("UPDATE source SET state='rejected' WHERE id=? AND state='review'", (row["id"],))
                    log(db, "screened", source=row["id"], provider=row["provider"],
                        details={"reason": "telegram_reference"})


def log(db, action, *, source=None, provider=None, details=None):
    db.execute("INSERT INTO event(at,source_id,provider,action,details) VALUES (?,?,?,?,?)",
               (now().isoformat(), source, provider, action, json.dumps(details, ensure_ascii=False) if details else None))


def state(path=REGISTRY):
    with closing(connect(path)) as db:
        row = dict(db.execute("SELECT * FROM settings WHERE id=1").fetchone())
        row["providers"] = json.loads(row["providers"])
        row["waiting_for_cycle"] = bool(row["state"] == "running" and row["next_at"]
                                        and row["next_at"] > now().isoformat())
        row["platforms"] = [dict(item) for item in db.execute("SELECT * FROM provider ORDER BY id")]
        return row


def configure(query, providers, minutes, verification_account=None, path=REGISTRY, *, auto_licensed=False):
    with closing(connect(path)) as db, db:
        previous = db.execute("SELECT query FROM settings WHERE id=1").fetchone()[0]
        db.execute("UPDATE settings SET query=?,providers=?,minutes=?,verification_account=?,next_at=?,auto_licensed=? WHERE id=1",
                   (query, json.dumps(providers), minutes, verification_account, now().isoformat(), int(auto_licensed)))
        if previous != query:
            db.execute("UPDATE provider SET next_at=NULL,cursor=''")
        log(db, "configured")


def control(action, path=REGISTRY):
    selected = {"start": "running", "pause": "paused", "stop": "stopped"}[action]
    with closing(connect(path)) as db, db:
        db.execute("UPDATE settings SET state=?, next_at=CASE WHEN ?='running' THEN ? ELSE next_at END WHERE id=1",
                   (selected, selected, now().isoformat()))
        log(db, selected)


def list_rows(table, limit, offset, path=REGISTRY, status=None):
    with closing(connect(path)) as db:
        predicate = " WHERE state=?" if table == "source" and status else ""
        query = ("SELECT * FROM source" if table == "source" else "SELECT * FROM event") + predicate
        params = (status,) if predicate else ()
        total = db.execute(f"SELECT count(*) FROM ({query})", params).fetchone()[0]
        rows = db.execute(query + " ORDER BY id DESC LIMIT ? OFFSET ?", (*params, limit, offset))
        items = [dict(row) for row in rows]
        if table == "source":
            for item in items:
                item["classification"] = source_kind(item["provider"], item["file"], item["username"],
                                                     item["format"], item["declared_license"])
        return {"total": total, "items": items}


def decision(key, action, license=None, attribution=None, evidence=None, path=REGISTRY):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM source WHERE id=?", (key,)).fetchone()
        if row is None:
            raise LookupError
        if action == "approve":
            if not row["file"] or not allowed_url(row["file"]):
                raise ValueError("Для джерела немає дозволеного файлового API")
            declared = LICENSE_NAMES.get(row["declared_license"].lower())
            if (license not in LICENSES or declared and declared != license
                    or any(word in row["declared_license"].lower() for word in ("-nc", "noncommercial", "non-commercial", "all rights reserved"))):
                raise ValueError("Ліцензія має дозволяти комерційне використання і відповідати підтвердженій публічній ліцензії")
            if not attribution or not evidence or not evidence.startswith("https://"):
                raise ValueError("Зазначте атрибуцію та HTTPS-посилання на умови використання файлу")
            db.execute("UPDATE source SET state='approved', license=?, attribution=?, evidence=?, next_at=NULL,automatic=0 WHERE id=?",
                       (license, attribution, evidence, key))
        else:
            db.execute("UPDATE source SET state=? WHERE id=?", ("rejected" if action == "reject" else "review", key))
        log(db, action, source=key, provider=row["provider"])


def source_kind(provider, file, username, format, declared_license):
    if not file and username and format == "link":
        return "telegram_reference"
    if not file:
        return "unclassified"
    if not LICENSE_NAMES.get(declared_license.lower()):
        return "unconfirmed_license"
    return "repository_file" if provider in {"github", "huggingface"} else "dataset"


def save_findings(db, name, findings, auto_licensed=False):
    for finding in findings[:100]:
        if not allowed_url(finding.page) or finding.file and not allowed_url(finding.file):
            continue
        existing = db.execute("SELECT id,state,declared_license FROM source WHERE provider=? AND page=? AND file=? AND username=?",
                              (name, finding.page, finding.file, finding.username)).fetchone()
        if existing:
            if existing["declared_license"] != finding.declared_license:
                db.execute("UPDATE source SET declared_license=?,state=CASE WHEN state='approved' THEN 'review' ELSE state END WHERE id=?",
                           (finding.declared_license, existing["id"]))
                log(db, "license_changed", source=existing["id"], provider=name)
            continue
        restricted = any(word in finding.declared_license.lower() for word in ("-nc", "noncommercial", "non-commercial", "all rights reserved"))
        kind = source_kind(name, finding.file, finding.username, finding.format, finding.declared_license)
        if kind == "telegram_reference" and db.execute(
                "SELECT 1 FROM source WHERE provider=? AND lower(username)=? AND file='' AND format='link' LIMIT 1",
                (name, finding.username.lower())).fetchone():
            continue
        initial = "unavailable" if restricted else "rejected" if kind == "telegram_reference" else "review"
        key = db.execute("""INSERT INTO source(provider,title,page,file,format,username,declared_license,found_at,state)
                            VALUES(?,?,?,?,?,?,?,?,?)""",
                         (name, finding.title, finding.page, finding.file, finding.format, finding.username,
                          finding.declared_license, now().isoformat(), initial)).lastrowid
        log(db, "found", source=key, provider=name)
        if initial == "rejected":
            log(db, "screened", source=key, provider=name, details={"reason": kind})
        license = LICENSE_NAMES.get(finding.declared_license.lower())
        if initial == "review" and auto_licensed and finding.catalog_license and license:
            db.execute("UPDATE source SET state='approved',license=?,attribution=?,evidence=?,automatic=1 WHERE id=?",
                       (license, finding.title, finding.page, key))
            log(db, "approve", source=key, provider=name)


def error_status(error):
    if isinstance(error, PermissionError):
        return "unavailable", 1440
    if isinstance(error, HTTPError):
        if error.code in {401, 403, 404} and not error.headers.get("Retry-After") and error.headers.get("X-RateLimit-Remaining") != "0":
            return "unavailable", 1440
        if error.code in {403, 429}:
            retry = error.headers.get("Retry-After", "")
            reset = error.headers.get("X-RateLimit-Reset", "")
            wait = int(retry) // 60 + 1 if retry.isdecimal() else 0
            if retry and not retry.isdecimal():
                try:
                    wait = int((parsedate_to_datetime(retry) - now()).total_seconds() // 60) + 1
                except (TypeError, ValueError, OverflowError):
                    pass
            return "rate_limited", max(1440, wait,
                                       (int(reset) - int(now().timestamp())) // 60 + 1 if reset.isdecimal() else 0)
    return "error", 60


def source_import(row, catalog, may_continue):
    if row["provider"] == "tgsonar":
        return refresh_tgsonar(catalog, may_continue=may_continue)
    if row["automatic"]:
        if not may_continue():
            raise InterruptedError("Перевірку дозволу призупинено")
        record_id = int(row["page"].rsplit("/", 1)[-1])
        fresh = get_json(f"https://zenodo.org/api/records/{record_id}")
        if not any(file.file == row["file"] and file.catalog_license
                   and LICENSE_NAMES.get(file.declared_license.lower()) == row["license"] for file in zenodo_files(fresh)):
            raise ValueError("Дозвіл Zenodo потребує повторної перевірки")
    with TemporaryDirectory(dir=catalog.parent) as directory:
        file = Path(directory) / ("source" + row["format"])
        with public_open(row["file"], "application/octet-stream") as response, file.open("wb") as output:
            if getattr(response, "headers", None) and response.headers.get_content_type() == "text/html":
                raise PermissionError("Файловий API повернув сторінку замість даних")
            total = 0
            if row["automatic"]:
                header = response.readline(8193)
                if len(header) > 8192 or not header.endswith(b"\n"):
                    raise ValueError("Потрібне погодження схеми CSV")
                line = header.decode("utf-8-sig").strip()
                fields = set(next(csv.reader([line], delimiter=";" if ";" in line else ",")))
                allowed = {"type", "kind", "username", "title", "description", "language", "country", "topic",
                           "members", "telegram_id", "observed_at", "link"}
                if not {"type", "username"}.issubset(fields) or fields - allowed:
                    raise ValueError("Потрібне погодження схеми CSV")
                output.write(header)
                total += len(header)
            while block := response.read(1024 * 1024):
                if not may_continue():
                    raise InterruptedError("Завантаження призупинено")
                total += len(block)
                if total > 256 * 1024 * 1024:
                    raise ValueError("Файл перевищує 256 МіБ для автоматичного імпорту")
                output.write(block)
        details = source_details("source-" + str(row["id"]), row["page"], row["license"], row["attribution"])
        return import_rows(catalog, file_rows(file), details, may_continue=may_continue)


def tick(path=REGISTRY, catalog=CATALOG, get=get_json, load=source_import, stopping=lambda: False, planned=None):
    instant = now()
    at = instant.isoformat()
    with closing(connect(path)) as db:
        with db:
            current = db.execute("""UPDATE settings SET lease_until=? WHERE id=1 AND state='running'
                 AND (next_at IS NULL OR next_at<=?) AND (lease_until IS NULL OR lease_until<=?) RETURNING *""",
                                 ((instant + timedelta(hours=1)).isoformat(), at, at)).fetchone()
        if current is None:
            return
        def running():
            return not stopping() and db.execute("SELECT state FROM settings WHERE id=1").fetchone()[0] == "running"

        def permitted_get(*args, **kwargs):
            if not running():
                raise InterruptedError("Сканування призупинено")
            return get(*args, **kwargs)

        try:
            interval = timedelta(minutes=current["minutes"])
            for name in json.loads(current["providers"]):
                if not running():
                    return
                info = db.execute("SELECT * FROM provider WHERE id=?", (name,)).fetchone()
                if any(value and value > at for value in (info["next_at"], info["blocked_until"])):
                    continue
                entry = None
                if planned is not None:
                    scope, descriptions = planned
                    with db:
                        db.execute("""CREATE TABLE IF NOT EXISTS preset_source_query(
                            scope TEXT NOT NULL, provider TEXT NOT NULL, position INTEGER NOT NULL, query TEXT NOT NULL,
                            cursor TEXT NOT NULL DEFAULT '', done INTEGER NOT NULL DEFAULT 0,
                            PRIMARY KEY(scope,provider,position))""")
                        if not db.execute("SELECT 1 FROM preset_source_query WHERE scope=? AND provider=? LIMIT 1",
                                          (scope, name)).fetchone():
                            db.executemany("INSERT INTO preset_source_query(scope,provider,position,query) VALUES(?,?,?,?)",
                                           ((scope, name, i, query) for i, query in enumerate(descriptions)))
                    entry = db.execute("""SELECT * FROM preset_source_query WHERE scope=? AND provider=? AND done=0
                                          ORDER BY position LIMIT 1""", (scope, name)).fetchone()
                    if entry is None:
                        continue
                try:
                    findings, cursor = ADAPTERS[name](entry["query"] if entry else current["query"],
                                                      entry["cursor"] if entry else info["cursor"], permitted_get)
                except InterruptedError:
                    return
                except Exception as error:
                    status, minutes = error_status(error)
                    with db:
                        db.execute("UPDATE provider SET status=?,blocked_until=? WHERE id=?",
                                   (status, (now() + timedelta(minutes=minutes)).isoformat(), name))
                        log(db, status, provider=name, details={"error": type(error).__name__})
                else:
                    with db:
                        latest = db.execute("SELECT query,state FROM settings WHERE id=1").fetchone()
                        if latest["query"] != current["query"] or latest["state"] != "running":
                            return
                        automatic = db.execute("SELECT auto_licensed FROM settings WHERE id=1").fetchone()[0]
                        save_findings(db, name, findings, automatic)
                        if entry:
                            db.execute("""UPDATE preset_source_query SET cursor=?,done=?
                                WHERE scope=? AND provider=? AND position=?""",
                                       (cursor, int(not cursor), scope, name, entry["position"]))
                        due = now() + (timedelta(minutes=5) if cursor else interval)
                        db.execute("UPDATE provider SET status='ok',cursor=?,next_at=?,blocked_until=NULL WHERE id=?",
                                   (info["cursor"] if entry else cursor, due.isoformat(), name))
            sources = db.execute("""SELECT * FROM source WHERE state='approved' AND (next_at IS NULL OR next_at<=?)
                                   AND (automatic=0 OR (SELECT auto_licensed FROM settings WHERE id=1)=1)
                                   ORDER BY next_at,id LIMIT 5""", (at,)).fetchall()
            for row in sources:
                if not running():
                    return
                try:
                    def allowed():
                        live = db.execute("""SELECT s.state, s.license, settings.state AS mode, settings.auto_licensed
                                             FROM source s CROSS JOIN settings WHERE s.id=?""", (row["id"],)).fetchone()
                        return (not stopping() and live and live["mode"] == "running" and live["state"] == "approved"
                                and live["license"] == row["license"] and (not row["automatic"] or live["auto_licensed"]))

                    counts = load(row, catalog, allowed)
                except InterruptedError:
                    return
                except Exception as error:
                    status, minutes = error_status(error)
                    with db:
                        if row["automatic"] and isinstance(error, ValueError):
                            db.execute("UPDATE source SET state='review' WHERE id=? AND state='approved'", (row["id"],))
                            log(db, "review", source=row["id"], provider=row["provider"])
                            continue
                        db.execute("UPDATE source SET next_at=?,state=CASE WHEN ?='unavailable' THEN 'unavailable' ELSE state END WHERE id=?",
                                   ((now() + timedelta(minutes=minutes)).isoformat(), status, row["id"]))
                        log(db, status, source=row["id"], provider=row["provider"], details={"error": type(error).__name__})
                else:
                    with db:
                        db.execute("""UPDATE source SET next_at=?,scanned_at=?,new_groups=new_groups+?,
                                      scanned_rows=scanned_rows+?,scans=scans+1 WHERE id=?""",
                                   ((now() + interval).isoformat(), now().isoformat(), counts["new"],
                                    sum(counts.get(key, 0) for key in ("new","updated","skipped","conflicts")), row["id"]))
                        log(db, "imported", source=row["id"], provider=row["provider"], details=counts)
        finally:
            with db:
                db.execute("UPDATE settings SET lease_until=NULL,next_at=? WHERE id=1",
                           ((now() + timedelta(minutes=5)).isoformat(),))


def metrics(path=REGISTRY, catalog=CATALOG):
    result = {"catalog": statistics(catalog), "growth": {}}
    with closing(connect(path)) as db:
        result["registry"] = dict(db.execute("SELECT state,count(*) FROM source GROUP BY state"))
        result["sources_found"] = db.execute("SELECT count(*) FROM source").fetchone()[0]
        result["file_candidates"] = db.execute("SELECT count(*) FROM source WHERE file!=''").fetchone()[0]
        result["approved_catalogs"] = db.execute("SELECT count(*) FROM source WHERE file!='' AND state='approved'").fetchone()[0]
    periods = {"day": 1, "week": 7, "month": 30}
    result["growth"] = dict.fromkeys(periods, 0)
    if catalog.exists():
        with closing(connect(catalog)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_growth'").fetchone():
                for period, days in periods.items():
                    since = (now().date() - timedelta(days=days - 1)).isoformat()
                    result["growth"][period] = db.execute(
                        "SELECT coalesce(sum(added),0) FROM catalog_growth WHERE day>=?", (since,)
                    ).fetchone()[0]
    return result

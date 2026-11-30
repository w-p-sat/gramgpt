"""Offline catalog of public group candidates and their provenance."""

import csv
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from snowballstemmer import stemmer

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "data" / "parser_v3.db"
TGSONAR = "https://tgsonar.com/ai/entities.json"
TERAGRAM = "https://doi.org/10.25625/GDCXQK"
LICENSES = {
    "CC0-1.0": "https://creativecommons.org/publicdomain/zero/1.0/",
    "CC-BY-4.0": "https://creativecommons.org/licenses/by/4.0/",
    "ODC-BY-1.0": "https://opendatacommons.org/licenses/by/1-0/",
}
BUILTINS = {
    "tgsonar": (TGSONAR, "CC-BY-4.0", "tgsonar.com"),
    "teragram": (TERAGRAM, "ODC-BY-1.0", "Golovin et al. (2026), doi:10.1609/icwsm.v20i1.42783"),
}
KINDS = {"chat": "group", "group": "group", "supergroup": "supergroup", "chattype.supergroup": "supergroup"}
USERNAME = re.compile(r"[a-zA-Z0-9_]{1,32}\Z")
WORDS = re.compile(r"[^\W_]+", re.UNICODE)
SYNONYMS = (
    ("робота", "вакансія", "работа", "вакансия", "job"),
    ("оренда", "аренда", "rent"),
    ("навчання", "обучение", "education"),
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS candidate (
    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, telegram_id INTEGER UNIQUE,
    title TEXT NOT NULL, description TEXT, kind TEXT NOT NULL, language TEXT,
    country TEXT, topic TEXT, members INTEGER, observed_at TEXT
);
CREATE TABLE IF NOT EXISTS origin (
    candidate_id INTEGER NOT NULL REFERENCES candidate(id) ON DELETE CASCADE,
    source TEXT NOT NULL, url TEXT NOT NULL, license TEXT NOT NULL, attribution TEXT NOT NULL,
    observed_at TEXT, imported_at TEXT NOT NULL,
    PRIMARY KEY (candidate_id, source, url, license, attribution)
);
CREATE INDEX IF NOT EXISTS origin_source ON origin(source, candidate_id);
CREATE VIRTUAL TABLE IF NOT EXISTS candidate_fts USING fts5(words, tokenize='unicode61');
CREATE TABLE IF NOT EXISTS catalog_growth (
    day TEXT PRIMARY KEY, added INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog_receipt (
    token TEXT PRIMARY KEY, result TEXT NOT NULL
);
"""


def connect(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.create_function("casefold", 1, lambda value: value.casefold() if value else "", deterministic=True)
    return db


def words(value):
    return WORDS.findall(value.casefold())


def stems(tokens):
    # Keep original words alongside stems for mixed-language queries.
    tokens = list(tokens)
    ukrainian = (re.sub(r"(ами|ями|ові|еві|ого|ього|ому|ування|ання|ення|ою|ею|ів|ах|ях|[аиіияуоюеє])$", "", token)
                 for token in tokens if len(token) >= 5 and re.fullmatch(r"[а-яіїєґ]+", token))
    return set(tokens).union(ukrainian, *(stemmer(lang).stemWords(tokens) for lang in ("russian", "english")))


def fts_query(value):
    clauses = []
    for word in words(value)[:16]:
        variants = stems([word])
        for group in SYNONYMS:
            if variants.intersection(stems(group)):
                variants.update(stems(group))
        clauses.append("(" + " OR ".join(f'"{token}"*' for token in sorted(variants)) + ")")
    return " AND ".join(clauses)


def source_details(source, url=None, license=None, attribution=None):
    if source in BUILTINS:
        url, license, attribution = BUILTINS[source]
    if not source or license not in LICENSES or not attribution or urlsplit(url or "").scheme != "https":
        raise ValueError("Потрібні HTTPS-джерело, дозволена ліцензія й атрибуція")
    return source, url, license, attribution


def file_rows(path):
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            sample = stream.read(4096)
            stream.seek(0)
            delimiter = ";" if sample.splitlines() and sample.splitlines()[0].count(";") > sample.splitlines()[0].count(",") else ","
            yield from csv.DictReader(stream, delimiter=delimiter)
    elif suffix == ".json":
        import ijson

        with path.open("rb") as stream:
            sample = stream.read(4096)
            first = sample.decode("utf-8-sig", errors="ignore").lstrip()[:1]
            stream.seek(3 if sample.startswith(b"\xef\xbb\xbf") else 0)
            if first not in ("[", "{"):
                raise ValueError("Очікується масив JSON або об’єкт із масивом items")
            yield from ijson.items(stream, "item" if first == "[" else "items.item")
    elif suffix == ".txt":
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                yield {"username": line.strip(), "type": "group"}
    elif suffix == ".xlsx":
        from parser_catalog_xlsx import xlsx_rows

        yield from xlsx_rows(path)
    elif suffix == ".parquet":
        from pyarrow.parquet import ParquetFile

        with ParquetFile(path) as parquet:
            columns = set(parquet.schema_arrow.names) & {
                "id", "chat_id", "telegram_id", "name", "title", "type", "description",
                "members_count", "lang", "score",
            }
            for batch in parquet.iter_batches(batch_size=2048, columns=sorted(columns)):
                yield from batch.to_pylist()
    else:
        raise ValueError("Підтримуються CSV, JSON, TXT, XLSX і Parquet")


def clean(value, limit):
    return str(value).strip()[:limit] if value is not None else None


def number(value):
    try:
        result = int(str(value))
    except (ValueError, TypeError):
        return None
    return result if -(2**63) < result < 2**63 else None


def candidate(row):
    if not isinstance(row, dict):
        return None
    kind = KINDS.get((clean(row.get("type") or row.get("kind"), 32) or "").casefold())
    username = clean(row.get("username") or row.get("name") or row.get("telegram") or row.get("link"), 256) or ""
    if "/" in username:
        try:
            url = urlsplit(username if "://" in username else "https://" + username)
        except ValueError:
            return None
        if url.scheme not in {"https", "http"} or url.netloc.lower() not in {"t.me", "telegram.me"}:
            return None
        username = url.path.strip("/")
    username = username.removeprefix("@").lower()
    if not kind or not USERNAME.fullmatch(username) or username.isdigit() or username in {
        "addstickers", "addtheme", "c", "iv", "joinchat", "login", "proxy", "s", "share", "socks",
    }:
        return None
    telegram_id = number(row.get("telegram_id"))
    if telegram_id and telegram_id > 0:
        telegram_id = -(10**12 + telegram_id) if kind == "supergroup" else -telegram_id
    members = number(next((row[key] for key in ("members_count", "members", "subscribers")
                           if row.get(key) not in (None, "")), None))
    language = clean(row.get("language") or row.get("lang"), 16)
    return {
        "username": username, "kind": kind, "telegram_id": telegram_id or None,
        "title": clean(row.get("title"), 255) or None, "description": clean(row.get("description"), 4096) or None,
        "language": language.lower().replace("_", "-").split("-", 1)[0] if language and language not in {"no_str", "und"} else None,
        "country": clean(row.get("country") or row.get("geography"), 80),
        "topic": clean(row.get("topic") or row.get("category"), 120),
        "members": members if members is not None and members >= 0 else None,
        "observed_at": clean(row.get("measured_at") or row.get("observed_at"), 40),
    }


def import_rows(path, rows, details, *, may_continue=None, receipt=None, only_new=False):
    imported = datetime.now(timezone.utc).isoformat()
    counts = dict(new=0, updated=0, skipped=0, conflicts=0)
    with closing(connect(path)) as db:
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            if receipt:
                saved = db.execute("SELECT result FROM catalog_receipt WHERE token=?", (receipt,)).fetchone()
                if saved:
                    return json.loads(saved[0])
            for index, raw in enumerate(rows):
                if may_continue and index % 256 == 0 and not may_continue():
                    raise InterruptedError("Імпорт призупинено")
                value = candidate(raw)
                if value is None:
                    counts["skipped"] += 1
                    continue
                by_name = db.execute("SELECT * FROM candidate WHERE username=:username", value).fetchone()
                by_id = db.execute("SELECT * FROM candidate WHERE telegram_id=:telegram_id", value).fetchone()
                if by_name and value["telegram_id"] and by_name["telegram_id"] not in (None, value["telegram_id"]):
                    counts["conflicts"] += 1
                    continue
                if only_new and (by_id or by_name):
                    db.execute("INSERT OR IGNORE INTO origin VALUES (?, ?, ?, ?, ?, ?, ?)",
                               ((by_id or by_name)["id"], *details, value["observed_at"], imported))
                    counts["duplicates"] = counts.get("duplicates", 0) + 1
                    continue
                if by_name and by_id and by_name["id"] != by_id["id"]:
                    counts["merged"] = counts.get("merged", 0) + 1
                    db.execute("""
                        INSERT OR IGNORE INTO origin SELECT ?, source, url, license, attribution, observed_at, imported_at
                        FROM origin WHERE candidate_id=?
                    """, (by_id["id"], by_name["id"]))
                    db.execute("DELETE FROM candidate_fts WHERE rowid=?", (by_name["id"],))
                    db.execute("DELETE FROM candidate WHERE id=?", (by_name["id"],))
                existing = by_id or by_name
                if existing:
                    counts["updated"] += 1
                    key = existing["id"]
                    if existing["observed_at"] and (value["observed_at"] or "") < existing["observed_at"]:
                        value["username"] = existing["username"]
                        value = {field: existing[field] if existing[field] is not None else incoming
                                 for field, incoming in value.items()}
                    else:
                        value = {field: incoming if incoming is not None else existing[field]
                                 for field, incoming in value.items()}
                    assignments = ", ".join(f"{field}=:{field}" for field in value)
                    db.execute(f"UPDATE candidate SET {assignments} WHERE id=:id", {**value, "id": key})
                else:
                    counts["new"] += 1
                    value["title"] = value["title"] or value["username"]
                    fields = ", ".join(value)
                    parameters = ", ".join(f":{field}" for field in value)
                    key = db.execute(f"INSERT INTO candidate ({fields}) VALUES ({parameters})", value).lastrowid
                db.execute("DELETE FROM candidate_fts WHERE rowid=?", (key,))
                material = " ".join(str(value[field] or "") for field in ("title", "description", "username", "topic"))
                db.execute("INSERT INTO candidate_fts(rowid, words) VALUES (?, ?)", (key, " ".join(sorted(stems(words(material))))))
                db.execute("""
                    INSERT INTO origin VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO UPDATE SET observed_at=coalesce(max(origin.observed_at, excluded.observed_at),
                        origin.observed_at, excluded.observed_at), imported_at=excluded.imported_at
                """, (key, *details, clean(raw.get("measured_at") or raw.get("observed_at"), 40), imported))
            if may_continue and not may_continue():
                raise InterruptedError("Імпорт призупинено")
            db.execute("""INSERT INTO catalog_growth VALUES (?, ?)
                       ON CONFLICT(day) DO UPDATE SET added=added+excluded.added""",
                       (imported[:10], counts["new"] - counts.get("merged", 0)))
            if receipt:
                db.execute("INSERT INTO catalog_receipt VALUES (?,?)", (receipt, json.dumps(counts)))
    return counts


def search(path, query="", *, language=None, country=None, topic=None, min_members=None, max_members=None, limit=25, offset=0):
    if not path.exists():
        return []
    match = fts_query(query)
    if query.strip() and not match:
        return []
    filters, args = [], []
    for field, op, value in (
        ("language", "=", language), ("country", "=", country), ("topic", "=", topic),
        ("members", ">=", min_members), ("members", "<=", max_members),
    ):
        if value is not None:
            column = f"casefold(c.{field})" if isinstance(value, str) else f"c.{field}"
            filters.append(f"{column} {op} ?")
            args.append(value.casefold() if isinstance(value, str) else value)
    tables, order = "candidate c", "c.id DESC"
    if match:
        tables += " JOIN candidate_fts ON candidate_fts.rowid=c.id"
        filters.append("candidate_fts MATCH ?")
        args.append(match)
        order = "bm25(candidate_fts), c.id"
    where = " WHERE " + " AND ".join(filters) if filters else ""
    with closing(connect(path)) as db:
        rows = db.execute(f"SELECT c.* FROM {tables}{where} ORDER BY {order} LIMIT ? OFFSET ?", (*args, limit, offset))
        return [with_origins(db, row) for row in rows]


def with_origins(db, row):
    origins = db.execute(
        "SELECT source,url,license,attribution,observed_at,imported_at FROM origin WHERE candidate_id=? ORDER BY source",
        (row["id"],),
    )
    return {**dict(row), "origins": [dict(origin) for origin in origins]}

def iter_target_catalog(path):
    if path.exists():
        with closing(connect(path)) as db:
            for row in db.execute("""SELECT c.*, (SELECT json_group_array(json_object('source',source))
                FROM origin WHERE candidate_id=c.id) AS sources_json FROM candidate c ORDER BY c.id DESC"""):
                item = dict(row)
                item["origins"] = json.loads(item.pop("sources_json"))
                yield item


def lookup_usernames(path, usernames):
    if not usernames or not path.exists():
        return {}
    hashes = sorted({name.lower() for name in usernames if name})
    if not hashes:
        return {}
    with closing(connect(path)) as db:
        rows = db.execute("SELECT * FROM candidate WHERE username IN (" + ",".join("?" for _ in hashes) + ")", hashes)
        return {row["username"]: with_origins(db, row) for row in rows}


def statistics(path):
    if not path.exists():
        return {"unique": 0, "russian": 0, "sources": []}
    with closing(connect(path)) as db:
        unique, russian = db.execute("SELECT count(*), count(*) FILTER (WHERE language='ru') FROM candidate").fetchone()
        sources = db.execute("SELECT source, count(DISTINCT candidate_id) AS groups FROM origin GROUP BY source ORDER BY source")
        return {"unique": unique, "russian": russian, "sources": [dict(row) for row in sources]}

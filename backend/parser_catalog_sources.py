import argparse
import asyncio
import json
import logging
import os
import sqlite3
import shutil
from contextlib import asynccontextmanager, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

from backup_sqlite import create_backup
from parser_catalog import CATALOG, TGSONAR, file_rows, import_rows, source_details, statistics

GRO_METADATA = ("https://data.goettingen-research-online.de/api/datasets/:persistentId/"
                "?persistentId=doi:10.25625/GDCXQK")
GRO_FILE = "https://data.goettingen-research-online.de/api/access/datafile/"


def teragram_rows(chats, languages, scratch):
    with closing(sqlite3.connect(scratch / "languages.sqlite")) as db:
        db.execute("CREATE TABLE language (id TEXT PRIMARY KEY, lang TEXT, score REAL)")
        db.executemany(
            """INSERT INTO language VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE
               SET lang=excluded.lang, score=excluded.score WHERE excluded.score > language.score""",
            ((str(row["chat_id"]), row["lang"], float(row["score"] or 0)) for row in file_rows(languages)),
        )
        for row in file_rows(chats):
            label = db.execute("SELECT lang FROM language WHERE id=? AND score>=0.8", (str(row["id"]),)).fetchone()
            yield {**row, "lang": label[0] if label and label[0] != "no_str" else None}


def refresh_tgsonar(path=CATALOG, *, may_continue=None):
    from ijson import items

    with TemporaryDirectory(dir=path.parent) as directory:
        file = Path(directory) / "tgsonar.json"
        request = Request(TGSONAR, headers={"User-Agent": "GramGPT Parser V3", "Accept": "application/json"})
        with urlopen(request, timeout=45) as response, file.open("wb") as output:
            if response.geturl() != TGSONAR:
                raise ValueError("Адреса експорту TGSonar змінилася")
            total = 0
            while block := response.read(1024 * 1024):
                if may_continue and not may_continue():
                    raise InterruptedError("Завантаження призупинено")
                total += len(block)
                if total > 512 * 1024 * 1024:
                    raise ValueError("Експорт TGSonar перевищив ліміт розміру")
                output.write(block)
        with file.open("rb") as stream:
            if next(items(stream, "license"), None) != "CC BY 4.0":
                raise ValueError("TGSonar не підтвердив ліцензію CC BY 4.0 у знімку")
        return import_rows(path, file_rows(file), source_details("tgsonar"), may_continue=may_continue)


def probe_teragram():
    with urlopen(GRO_METADATA, timeout=15) as response:
        payload = json.load(response)
    return [
        {"file": row["label"], "restricted": row["restricted"], "id": row["dataFile"]["id"]}
        for row in payload["data"]["latestVersion"]["files"]
        if row["label"] in {"chats.parquet", "chat_language.parquet"}
    ]


def import_teragram(path):
    files = {row["file"]: row for row in probe_teragram()}
    names = ("chats.parquet", "chat_language.parquet")
    if any(name not in files or files[name]["restricted"] is not False for name in names):
        raise ValueError("GRO.data не підтвердив відкритий доступ до обох таблиць")
    with TemporaryDirectory(dir=path.parent) as directory:
        scratch = Path(directory)
        for name in names:
            url = GRO_FILE + str(int(files[name]["id"]))
            with urlopen(url, timeout=45) as response, (scratch / name).open("wb") as output:
                if not response.geturl().startswith("https://"):
                    raise ValueError("GRO.data не надав захищене посилання")
                shutil.copyfileobj(response, output, length=1024 * 1024)
        return import_rows(path, teragram_rows(*(scratch / name for name in names), scratch), source_details("teragram"))


def import_local(path, file, details, languages=None):
    if languages is None:
        return import_rows(path, file_rows(file), details)
    if details[0] != "teragram":
        raise ValueError("Таблиця мов підтримується для TeraGram")
    with TemporaryDirectory(dir=path.parent) as directory:
        return import_rows(path, teragram_rows(file, languages, Path(directory)), details)


def refresh_approved_files(manifest):
    with manifest.open(encoding="utf-8-sig") as stream:
        sources = json.load(stream)
    for source in sources:
        if source.get("approved") is not True or source.get("enabled") is not True:
            continue
        try:
            details = source_details(source["source"], source.get("url"), source.get("license"), source.get("attribution"))
            languages = source.get("languages")
            import_local(CATALOG, manifest.parent / source["file"], details, manifest.parent / languages if languages else None)
        except (OSError, ValueError, KeyError):
            logging.getLogger(__name__).exception("Не вдалося оновити дозволене файлове джерело")


@asynccontextmanager
async def auto_refresh():
    tgsonar = os.getenv("GRAMGPT_PARSER_TGSONAR_AUTO") == os.getenv("GRAMGPT_PARSER_TGSONAR_APPROVED") == "1"
    manifest = os.getenv("GRAMGPT_PARSER_SOURCE_MANIFEST")
    if not tgsonar and not manifest:
        yield
        return
    stop = asyncio.Event()
    jobs = []
    if tgsonar:
        jobs.append((refresh_tgsonar, ()))
    if manifest:
        jobs.append((refresh_approved_files, (Path(manifest),)))

    async def loop():
        while not stop.is_set():
            for callback, args in jobs:
                if stop.is_set():
                    return
                try:
                    await asyncio.to_thread(callback, *args)
                except Exception:
                    logging.getLogger(__name__).exception("Не вдалося автоматично оновити каталог груп")
            try:
                await asyncio.wait_for(stop.wait(), timeout=86400)
            except TimeoutError:
                continue

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        stop.set()
        await task


def main():
    parser = argparse.ArgumentParser(description="Офлайн-каталог Parser V3")
    parser.add_argument("--db", type=Path, default=CATALOG)
    commands = parser.add_subparsers(dest="command", required=True)
    load = commands.add_parser("import")
    load.add_argument("file", type=Path)
    load.add_argument("--source", required=True)
    load.add_argument("--url")
    load.add_argument("--license")
    load.add_argument("--attribution")
    load.add_argument("--languages", type=Path)
    load.add_argument("--approved", action="store_true", required=True)
    commands.add_parser("teragram").add_argument("--approved", action="store_true", required=True)
    for name in ("tgsonar", "probe-teragram", "stats", "backup"):
        commands.add_parser(name)
    options = parser.parse_args()
    path = options.db.resolve()
    if options.command == "import":
        details = source_details(options.source, options.url, options.license, options.attribution)
        result = import_local(path, options.file, details, options.languages)
    elif options.command == "tgsonar":
        result = refresh_tgsonar(path)
    elif options.command == "teragram":
        try:
            result = import_teragram(path)
        except (OSError, ValueError, KeyError) as error:
            parser.exit(1, f"Не вдалося імпортувати TeraGram ({type(error).__name__}).\n")
    elif options.command == "probe-teragram":
        try:
            result = probe_teragram()
        except (OSError, ValueError, KeyError) as error:
            parser.exit(1, f"Не вдалося перевірити GRO.data ({type(error).__name__}).\n")
    elif options.command == "backup":
        result = {"backup": str(create_backup(path, path.parent / "backups"))}
    else:
        result = statistics(path)
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()

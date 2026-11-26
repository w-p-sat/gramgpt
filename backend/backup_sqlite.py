import argparse
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


def read_only(path: Path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def verify(path: Path):
    with closing(read_only(path)) as connection:
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite не пройшла перевірку цілісності")


def copy_database(source: Path, destination: Path):
    with closing(read_only(source)) as original, closing(sqlite3.connect(destination)) as copy:
        original.backup(copy)


def create_backup(source: Path, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    destination = directory / f"{source.stem}_{stamp}_{uuid4().hex[:8]}.db"
    partial = destination.with_suffix(".partial")
    try:
        copy_database(source, partial)
        verify(partial)
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)
    return destination


def restore(source: Path, destination: Path, directory: Path) -> Path | None:
    if source.resolve() == destination.resolve():
        raise ValueError("Копія і ціль мають бути різними файлами")
    verify(source)
    previous = create_backup(destination, directory) if destination.exists() else None
    destination.parent.mkdir(parents=True, exist_ok=True)
    copy_database(source, destination)
    verify(destination)
    return previous


def main():
    parser = argparse.ArgumentParser(description="Резервне копіювання SQLite")
    parser.add_argument("action", choices=("create", "verify", "restore"))
    parser.add_argument("source", type=Path)
    parser.add_argument("--directory", type=Path,
                        default=Path(__file__).resolve().parents[1] / "data" / "backups")
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--confirm-stopped", action="store_true")
    args = parser.parse_args()
    if args.action == "restore" and (not args.destination or not args.confirm_stopped):
        parser.error("Для відновлення зупиніть програму та вкажіть --destination і --confirm-stopped")
    try:
        if args.action == "create":
            print(create_backup(args.source, args.directory))
        elif args.action == "verify":
            verify(args.source)
            print("OK")
        else:
            previous = restore(args.source, args.destination, args.directory)
            print(f"OK. Попередня копія: {previous}" if previous else "OK")
    except (sqlite3.Error, OSError, ValueError):
        parser.exit(1, "Помилка SQLite або файлової системи. Готові копії збережено.\n")


if __name__ == "__main__":
    main()

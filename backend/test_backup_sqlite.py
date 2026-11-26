import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from backup_sqlite import create_backup, read_only, restore, verify


class BackupTests(unittest.TestCase):
    def test_wal_snapshot_and_restore_with_rollback_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            live = root / "live.db"
            with closing(sqlite3.connect(live)) as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("CREATE TABLE entry (value TEXT)")
                connection.execute("INSERT INTO entry VALUES ('original')")
                connection.commit()
                snapshot = create_backup(live, root / "backups")
                connection.execute("UPDATE entry SET value = 'updated'")
                connection.commit()
            rollback = restore(snapshot, live, root / "backups")
            for path, expected in [(live, "original"), (rollback, "updated")]:
                verify(path)
                with closing(read_only(path)) as connection:
                    self.assertEqual(connection.execute("SELECT value FROM entry").fetchone(), (expected,))

    def test_invalid_backup_leaves_existing_destination_intact(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "broken.db"
            source.write_text("invalid SQLite")
            destination = root / "live.db"
            with closing(sqlite3.connect(destination)) as connection:
                connection.execute("CREATE TABLE keep (id INTEGER)")
            with self.assertRaises(sqlite3.DatabaseError):
                restore(source, destination, root / "backups")
            verify(destination)
            with self.assertRaises(sqlite3.DatabaseError):
                create_backup(source, root / "backups")
            self.assertEqual(list((root / "backups").iterdir()), [])

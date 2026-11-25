
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from datetime import datetime, timezone


class AccountCoordinator:
    def __init__(self):
        self.db_path = Path(__file__).resolve().parent / "data" / "coordinator.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.default_settings = {
            "enabled": False,
            "maxPostsPerGroupPerDay": 2,
            "preventDuplicates": True,
            "requireApproval": True
        }

        self.init_db()
        self.init_activity_log()

    def init_db(self):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS coordinator_settings (
                    id INTEGER PRIMARY KEY,
                    settings TEXT NOT NULL
                )
            """)
            
            conn.execute("""
                CREATE TABLE IF NOT EXISTS coordinator_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    assigned_account_id INTEGER,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                )
            """)


    def init_activity_log(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS coordinator_activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER,
                    group_id INTEGER,
                    action_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    details TEXT
                )
            """)


    def get_settings(self):
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT settings FROM coordinator_settings WHERE id = 1"
            ).fetchone()

        if row:
            return {
                **self.default_settings,
                **json.loads(row[0])
            }

        return self.default_settings.copy()

    def update_settings(self, new_settings):
        settings = {
            **self.get_settings(),
            **new_settings
        }

        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                INSERT INTO coordinator_settings (id, settings)
                VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET settings = excluded.settings
            """, (json.dumps(settings),))

        return settings

    def log_activity(
        self,
        action_type,
        status,
        account_id=None,
        group_id=None,
        details=None
    ):
        allowed_statuses = {
            "pending",
            "success",
            "error",
            "skipped"
        }

        if status not in allowed_statuses:
            raise ValueError("Некоректний статус операції")

        created_at = datetime.now(timezone.utc).isoformat()

        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                """
                INSERT INTO coordinator_activity (
                    account_id,
                    group_id,
                    action_type,
                    status,
                    created_at,
                    details
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    group_id,
                    action_type,
                    status,
                    created_at,
                    details
                )
            )

            activity_id = cursor.lastrowid

        return {
            "id": activity_id,
            "account_id": account_id,
            "group_id": group_id,
            "action_type": action_type,
            "status": status,
            "created_at": created_at,
            "details": details
        }


    def get_active_groups(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row

            rows = conn.execute("""
                SELECT
                    id,
                    username,
                    assigned_account_id,
                    enabled,
                    created_at
                FROM coordinator_groups
                WHERE enabled = 1
                ORDER BY id DESC
            """).fetchall()

        return [
            dict(row)
            for row in rows
        ]


    def get_status(self):
        settings = self.get_settings()

        return {
            "enabled": settings["enabled"],
            "accounts_assigned": 0,
            "groups_assigned": 0,
            "pending_approvals": 0,
            "last_activity": None,
            "checked_at": datetime.now(timezone.utc).isoformat()
        }


account_coordinator = AccountCoordinator()

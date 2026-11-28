"""SQLite connection and schema initialization."""

import sqlite3
from pathlib import Path
from threading import RLock

from ai_knowledge_bot.time_utils import utc_now


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self._lock = RLock()

    def initialize(self) -> None:
        with self._lock, self.connection:
            self.connection.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )"""
            )
            applied = {row[0] for row in self.connection.execute("SELECT version FROM schema_migrations")}
            migration_dir = Path(__file__).with_name("migrations")
            for migration in sorted(migration_dir.glob("[0-9][0-9][0-9]_*.sql")):
                version = int(migration.name.split("_", 1)[0])
                if version not in applied:
                    self.connection.executescript(migration.read_text(encoding="utf-8"))
                    self.connection.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                        (version, utc_now()),
                    )

    def ensure_user(self, telegram_id: int) -> int:
        with self._lock, self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO users(telegram_id, created_at) VALUES (?, ?)",
                (telegram_id, utc_now()),
            )
            row = self.connection.execute("SELECT id FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
            return int(row["id"])

    def close(self) -> None:
        self.connection.close()

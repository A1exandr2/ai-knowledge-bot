"""Persistent, single-consumer SQLite job queue."""

from dataclasses import dataclass
from threading import RLock

from ai_knowledge_bot.db import Database
from ai_knowledge_bot.time_utils import utc_now


@dataclass(frozen=True)
class Job:
    id: int
    user_id: int
    telegram_id: int
    youtube_id: str
    url: str
    mode: str
    status: str
    attempts: int
    title: str | None
    channel: str | None
    duration_sec: int | None
    progress: str | None


class JobQueue:
    def __init__(self, db: Database):
        self.db = db
        self._lock = RLock()

    def enqueue(self, user_id: int, youtube_id: str, url: str, mode: str, *, title=None, channel=None, duration_sec=None) -> int:
        if mode not in {"quick", "deep"}:
            raise ValueError("mode must be 'quick' or 'deep'")
        with self._lock, self.db.connection:
            cursor = self.db.connection.execute(
                """INSERT INTO jobs(user_id, youtube_id, url, mode, title, channel, duration_sec, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (user_id, youtube_id, url, mode, title, channel, duration_sec, utc_now()),
            )
            return int(cursor.lastrowid)

    def claim_next(self) -> Job | None:
        with self._lock:
            connection = self.db.connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT id FROM jobs WHERE status='queued' ORDER BY created_at, id LIMIT 1"
                ).fetchone()
                if row is None:
                    connection.commit()
                    return None
                now = utc_now()
                connection.execute(
                    "UPDATE jobs SET status='running', attempts=attempts+1, started_at=?, progress='starting' WHERE id=? AND status='queued'",
                    (now, row["id"]),
                )
                connection.commit()
                return self._fetch_job(row["id"])
            except Exception:
                connection.rollback()
                raise

    def recover_interrupted(self, max_attempts: int | None = None) -> int:
        with self._lock, self.db.connection:
            if max_attempts is not None:
                self.db.connection.execute(
                    """UPDATE jobs SET status='failed', error_code='processing_failed', finished_at=?, progress=NULL
                       WHERE status='running' AND attempts>=?""",
                    (utc_now(), max_attempts),
                )
            cursor = self.db.connection.execute(
                "UPDATE jobs SET status='queued', started_at=NULL, progress=NULL WHERE status='running'"
                + (" AND attempts<?" if max_attempts is not None else ""),
                (() if max_attempts is None else (max_attempts,)),
            )
            return cursor.rowcount

    def list_jobs(self) -> list[Job]:
        with self._lock:
            rows = self.db.connection.execute("SELECT id FROM jobs ORDER BY id").fetchall()
            return [self._fetch_job(row["id"]) for row in rows]

    def list_for_user(self, telegram_id: int) -> list[Job]:
        with self._lock:
            rows = self.db.connection.execute(
                """SELECT j.id FROM jobs j JOIN users u ON u.id=j.user_id WHERE u.telegram_id=? AND (
                       j.status IN ('queued', 'running') OR j.id IN (
                           SELECT recent.id FROM jobs recent JOIN users recent_user ON recent_user.id=recent.user_id
                           WHERE recent_user.telegram_id=? AND recent.status IN ('succeeded', 'failed', 'cancelled')
                           ORDER BY recent.id DESC LIMIT 10
                       )) ORDER BY j.id""",
                (telegram_id, telegram_id),
            ).fetchall()
            return [self._fetch_job(row["id"]) for row in rows]

    def cancel_queued(self, job_id: int, telegram_id: int) -> bool:
        with self._lock, self.db.connection:
            cursor = self.db.connection.execute(
                """UPDATE jobs SET status='cancelled', finished_at=? WHERE id=? AND status='queued'
                   AND user_id=(SELECT id FROM users WHERE telegram_id=?)""",
                (utc_now(), job_id, telegram_id),
            )
            return cursor.rowcount == 1

    def cancel_oldest_queued(self, telegram_id: int) -> Job | None:
        with self._lock:
            row = self.db.connection.execute(
                "SELECT j.id FROM jobs j JOIN users u ON u.id=j.user_id WHERE u.telegram_id=? AND j.status='queued' "
                "ORDER BY j.created_at, j.id LIMIT 1", (telegram_id,),
            ).fetchone()
            if row is None or not self.cancel_queued(row["id"], telegram_id):
                return None
            return self._fetch_job(row["id"])

    def update_progress(self, job_id: int, progress: str) -> None:
        with self._lock, self.db.connection:
            cursor = self.db.connection.execute(
                "UPDATE jobs SET progress=? WHERE id=? AND status='running'", (progress[:100], job_id)
            )
            if cursor.rowcount != 1:
                raise ValueError("job is not running")

    def requeue(self, job_id: int) -> None:
        with self._lock, self.db.connection:
            cursor = self.db.connection.execute(
                "UPDATE jobs SET status='queued', started_at=NULL, progress='retrying' WHERE id=? AND status='running'",
                (job_id,),
            )
            if cursor.rowcount != 1:
                raise ValueError("job is not running")

    def finish(self, job_id: int, *, error_code: str | None = None) -> None:
        status = "failed" if error_code else "succeeded"
        with self._lock, self.db.connection:
            cursor = self.db.connection.execute(
                "UPDATE jobs SET status=?, error_code=?, finished_at=?, progress=NULL WHERE id=? AND status='running'",
                (status, error_code, utc_now(), job_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("job is not running")

    def _fetch_job(self, job_id: int) -> Job:
        row = self.db.connection.execute(
            "SELECT j.*, u.telegram_id FROM jobs j JOIN users u ON u.id=j.user_id WHERE j.id=?", (job_id,)
        ).fetchone()
        if row is None:
            raise LookupError("job not found")
        return Job(row["id"], row["user_id"], row["telegram_id"], row["youtube_id"], row["url"], row["mode"],
                   row["status"], row["attempts"], row["title"], row["channel"], row["duration_sec"], row["progress"])

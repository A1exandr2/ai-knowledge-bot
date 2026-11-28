"""Owner-scoped Telegram chat session and history storage."""

import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from ai_knowledge_bot.db import Database
from ai_knowledge_bot.knowledge import KnowledgeItem
from ai_knowledge_bot.time_utils import utc_now

MAX_CHAT_TITLE = 128
MAX_MESSAGE_LENGTH = 20_000


@dataclass(frozen=True)
class ChatSession:
    id: str
    owner_telegram_id: int
    telegram_chat_id: int
    thread_id: int
    title: str
    answer_mode: str
    rag_mode: str
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ChatMessage:
    id: int
    session_id: str
    role: str
    content: str
    created_at: str


@dataclass(frozen=True)
class ConversationMemory:
    summary: str
    summarized_through_message_id: int


@dataclass(frozen=True)
class WebSource:
    title: str
    url: str
    excerpt: str = ""
    publisher_type: str = "third_party"
    created_at: str = ""


class ChatRepository:
    """Persist private-topic sessions; every lookup is scoped to Telegram owner."""

    def __init__(self, db: Database):
        self.db = db

    def create_session(self, owner_telegram_id: int, title: str, thread_id: int,
                       telegram_chat_id: int | None = None) -> str:
        title = title.strip() if isinstance(title, str) else ""
        if not title or len(title) > MAX_CHAT_TITLE:
            raise ValueError("chat title length is out of bounds")
        if type(thread_id) is not int or thread_id <= 0:
            raise ValueError("invalid Telegram topic ID")
        if telegram_chat_id is None:
            telegram_chat_id = owner_telegram_id
        if type(telegram_chat_id) is not int or telegram_chat_id != owner_telegram_id:
            raise ValueError("AI chats must belong to the owner's private Telegram chat")
        # The authorised owner may start AI chats before submitting any videos.
        self.db.ensure_user(owner_telegram_id)
        with self.db._lock, self.db.connection:
            user = self.db.connection.execute(
                "SELECT id FROM users WHERE telegram_id=?", (owner_telegram_id,),
            ).fetchone()
            chat_id = str(uuid.uuid4())
            now = utc_now()
            try:
                self.db.connection.execute(
                    """INSERT INTO chat_sessions
                       (id,user_id,telegram_chat_id,thread_id,title,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (chat_id, user["id"], telegram_chat_id, thread_id, title, now, now),
                )
            except sqlite3.IntegrityError as exc:
                if "UNIQUE constraint failed" in str(exc):
                    raise ValueError("Telegram topic is already linked to a chat") from exc
                raise
            return chat_id

    def list_sessions(self, owner_telegram_id: int) -> tuple[ChatSession, ...]:
        with self.db._lock:
            rows = self.db.connection.execute(
                """SELECT s.*, u.telegram_id AS owner_telegram_id
                   FROM chat_sessions s JOIN users u ON u.id=s.user_id
                   WHERE u.telegram_id=? AND s.status='active'
                   ORDER BY s.updated_at DESC,s.id""",
                (owner_telegram_id,),
            ).fetchall()
        return tuple(_session(row) for row in rows)

    def get_session(self, session_id: str, owner_telegram_id: int) -> ChatSession | None:
        with self.db._lock:
            row = self.db.connection.execute(
                """SELECT s.*, u.telegram_id AS owner_telegram_id
                   FROM chat_sessions s JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND u.telegram_id=?""",
                (session_id, owner_telegram_id),
            ).fetchone()
        return _session(row) if row else None

    def get_session_by_topic(self, telegram_chat_id: int, thread_id: int,
                             owner_telegram_id: int) -> ChatSession | None:
        with self.db._lock:
            row = self.db.connection.execute(
                """SELECT s.*,u.telegram_id AS owner_telegram_id FROM chat_sessions s
                   JOIN users u ON u.id=s.user_id
                   WHERE s.telegram_chat_id=? AND s.thread_id=? AND u.telegram_id=?
                     AND s.status='active'""",
                (telegram_chat_id, thread_id, owner_telegram_id),
            ).fetchone()
        return _session(row) if row else None

    def rename_session(self, session_id: str, owner_telegram_id: int, title: str) -> bool:
        title = title.strip() if isinstance(title, str) else ""
        if not title or len(title) > MAX_CHAT_TITLE:
            raise ValueError("chat title length is out of bounds")
        with self.db._lock, self.db.connection:
            cursor = self.db.connection.execute(
                """UPDATE chat_sessions SET title=?,updated_at=?
                   WHERE id=? AND user_id=(SELECT id FROM users WHERE telegram_id=?)
                     AND status='active'""",
                (title, utc_now(), session_id, owner_telegram_id),
            )
            return cursor.rowcount == 1

    def delete_session(self, session_id: str, owner_telegram_id: int) -> bool:
        with self.db._lock, self.db.connection:
            cursor = self.db.connection.execute(
                """DELETE FROM chat_sessions
                   WHERE id=? AND user_id=(SELECT id FROM users WHERE telegram_id=?)""",
                (session_id, owner_telegram_id),
            )
            return cursor.rowcount == 1

    def set_rag_mode(self, session_id: str, owner_telegram_id: int, mode: str) -> bool:
        if mode not in {"auto", "library"}:
            raise ValueError("invalid RAG mode")
        with self.db._lock, self.db.connection:
            cursor = self.db.connection.execute(
                """UPDATE chat_sessions SET rag_mode=?,updated_at=?
                   WHERE id=? AND user_id=(SELECT id FROM users WHERE telegram_id=?) AND status='active'""",
                (mode, utc_now(), session_id, owner_telegram_id),
            )
            return cursor.rowcount == 1

    def add_message(self, session_id: str, owner_telegram_id: int, role: str, content: str) -> int:
        if role not in {"user", "assistant"}:
            raise ValueError("invalid chat message role")
        if not isinstance(content, str) or not content.strip() or len(content.strip()) > MAX_MESSAGE_LENGTH:
            raise ValueError("chat message length is out of bounds")
        with self.db._lock, self.db.connection:
            session = self.db.connection.execute(
                """SELECT s.id FROM chat_sessions s JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND u.telegram_id=? AND s.status='active'""",
                (session_id, owner_telegram_id),
            ).fetchone()
            if session is None:
                raise LookupError("chat session not found")
            now = utc_now()
            cursor = self.db.connection.execute(
                "INSERT INTO chat_messages(session_id,role,content,created_at) VALUES(?,?,?,?)",
                (session_id, role, content.strip(), now),
            )
            self.db.connection.execute(
                "UPDATE chat_sessions SET updated_at=? WHERE id=?", (now, session_id),
            )
            return int(cursor.lastrowid)

    def add_user_message_once(
        self, session_id: str, owner_telegram_id: int, content: str, telegram_message_id: int | None,
    ) -> int | None:
        """Insert a Telegram user message once; None means this update was already stored."""
        if telegram_message_id is not None and (type(telegram_message_id) is not int or telegram_message_id <= 0):
            raise ValueError("invalid Telegram message ID")
        if not isinstance(content, str) or not content.strip() or len(content.strip()) > MAX_MESSAGE_LENGTH:
            raise ValueError("chat message length is out of bounds")
        with self.db._lock, self.db.connection:
            session = self.db.connection.execute(
                """SELECT s.id FROM chat_sessions s JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND u.telegram_id=? AND s.status='active'""",
                (session_id, owner_telegram_id),
            ).fetchone()
            if session is None:
                raise LookupError("chat session not found")
            if telegram_message_id is not None:
                existing = self.db.connection.execute(
                    "SELECT id FROM chat_messages WHERE session_id=? AND telegram_message_id=?",
                    (session_id, telegram_message_id),
                ).fetchone()
                if existing is not None:
                    return None
            now = utc_now()
            cursor = self.db.connection.execute(
                """INSERT INTO chat_messages(session_id,role,content,created_at,telegram_message_id)
                   VALUES(?, 'user', ?, ?, ?)""",
                (session_id, content.strip(), now, telegram_message_id),
            )
            self.db.connection.execute(
                "UPDATE chat_sessions SET updated_at=? WHERE id=?", (now, session_id),
            )
            return int(cursor.lastrowid)

    def add_assistant_message(
        self, session_id: str, owner_telegram_id: int, content: str,
        sources: Sequence[tuple[KnowledgeItem, str]], web_sources: Sequence[WebSource] = (),
    ) -> int:
        """Atomically save the answer and its owner-validated source snapshots."""
        if not isinstance(content, str) or not content.strip() or len(content.strip()) > MAX_MESSAGE_LENGTH:
            raise ValueError("chat message length is out of bounds")
        if any(not _safe_web_source(item) for item in web_sources):
            raise ValueError("invalid web source snapshot")
        with self.db._lock, self.db.connection:
            session = self.db.connection.execute(
                """SELECT s.id FROM chat_sessions s JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND u.telegram_id=? AND s.status='active'""",
                (session_id, owner_telegram_id),
            ).fetchone()
            if session is None:
                raise LookupError("chat session not found")
            for item, _source_url in sources:
                saved = self.db.connection.execute(
                    """SELECT k.id FROM knowledge_items k JOIN users u ON u.id=k.user_id
                       WHERE k.id=? AND u.telegram_id=?""",
                    (item.id, owner_telegram_id),
                ).fetchone()
                if saved is None:
                    raise LookupError("knowledge source not found")
            now = utc_now()
            cursor = self.db.connection.execute(
                "INSERT INTO chat_messages(session_id,role,content,created_at) VALUES(?,'assistant',?,?)",
                (session_id, content.strip(), now),
            )
            message_id = int(cursor.lastrowid)
            self.db.connection.executemany(
                """INSERT INTO chat_message_sources
                   (message_id,knowledge_item_id,title_snapshot,source_url_snapshot,video_start_sec_snapshot)
                   VALUES(?,?,?,?,?)""",
                [
                    (message_id, item.id, item.title[:300], source_url[:2048], item.video_start_sec)
                    for item, source_url in sources
                ],
            )
            self.db.connection.executemany(
                """INSERT INTO chat_message_web_sources
                   (message_id,title_snapshot,source_url_snapshot,excerpt_snapshot,publisher_type) VALUES(?,?,?,?,?)""",
                [(message_id, item.title[:300] or item.url[:300], item.url[:2048], item.excerpt[:1800], item.publisher_type)
                 for item in web_sources],
            )
            self.db.connection.execute(
                "UPDATE chat_sessions SET updated_at=? WHERE id=?", (now, session_id),
            )
            return message_id

    def list_messages(self, session_id: str, owner_telegram_id: int,
                      limit: int = 100) -> tuple[ChatMessage, ...]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("message limit is out of bounds")
        with self.db._lock:
            rows = self.db.connection.execute(
                """SELECT m.* FROM chat_messages m
                   JOIN chat_sessions s ON s.id=m.session_id
                   JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND u.telegram_id=?
                   ORDER BY m.id DESC LIMIT ?""",
                (session_id, owner_telegram_id, limit),
            ).fetchall()
        return tuple(_message(row) for row in reversed(rows))

    def list_latest_assistant_knowledge_sources(
        self, session_id: str, owner_telegram_id: int, limit: int = 5,
    ) -> tuple[tuple[str, str, int], ...]:
        """Return source IDs/titles from the latest successful sourced answer in this owned session.

        Later assistant fallbacks have no source rows and must not erase the last useful
        library anchor. The caller reloads each ID through KnowledgeRepository before use.
        """
        if type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError("knowledge source limit is out of bounds")
        with self.db._lock:
            rows = self.db.connection.execute(
                """SELECT cms.knowledge_item_id,cms.title_snapshot,m.id AS answer_message_id
                   FROM chat_messages m
                   JOIN chat_message_sources cms ON cms.message_id=m.id
                   JOIN chat_sessions s ON s.id=m.session_id
                   JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND u.telegram_id=? AND s.status='active'
                     AND cms.knowledge_item_id IS NOT NULL
                     AND m.role='assistant'
                     AND m.id=(SELECT MAX(m2.id) FROM chat_messages m2
                               JOIN chat_message_sources cms2 ON cms2.message_id=m2.id
                               WHERE m2.session_id=s.id AND m2.role='assistant'
                                 AND cms2.knowledge_item_id IS NOT NULL)
                   ORDER BY cms.id LIMIT ?""",
                (session_id, owner_telegram_id, limit),
            ).fetchall()
        return tuple(
            (str(row["knowledge_item_id"]), str(row["title_snapshot"]), int(row["answer_message_id"]))
            for row in rows
        )

    def get_conversation_memory(
        self, session_id: str, owner_telegram_id: int,
    ) -> ConversationMemory | None:
        with self.db._lock:
            row = self.db.connection.execute(
                """SELECT s.conversation_summary,s.summary_through_message_id
                   FROM chat_sessions s JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND u.telegram_id=? AND s.status='active'""",
                (session_id, owner_telegram_id),
            ).fetchone()
        if row is None:
            return None
        return ConversationMemory(row["conversation_summary"], int(row["summary_through_message_id"]))

    def get_messages_after(
        self, session_id: str, owner_telegram_id: int, after_message_id: int, limit: int = 100,
    ) -> tuple[ChatMessage, ...]:
        if type(after_message_id) is not int or after_message_id < 0:
            raise ValueError("invalid conversation message cursor")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("message limit is out of bounds")
        with self.db._lock:
            rows = self.db.connection.execute(
                """SELECT m.* FROM chat_messages m
                   JOIN chat_sessions s ON s.id=m.session_id
                   JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND u.telegram_id=? AND m.id>?
                   ORDER BY m.id LIMIT ?""",
                (session_id, owner_telegram_id, after_message_id, limit),
            ).fetchall()
        return tuple(_message(row) for row in rows)

    def list_recent_web_sources(
        self, session_id: str, owner_telegram_id: int, limit: int = 5,
    ) -> tuple[WebSource, ...]:
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("web source limit is out of bounds")
        with self.db._lock:
            rows = self.db.connection.execute(
                """SELECT w.title_snapshot,w.source_url_snapshot,w.excerpt_snapshot,w.publisher_type,m.created_at
                   FROM chat_message_web_sources w
                   JOIN chat_messages m ON m.id=w.message_id
                   JOIN chat_sessions s ON s.id=m.session_id
                   JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND u.telegram_id=? AND s.status='active'
                   ORDER BY m.id DESC,w.id LIMIT ?""",
                (session_id, owner_telegram_id, limit),
            ).fetchall()
        return tuple(WebSource(
            row["title_snapshot"], row["source_url_snapshot"], row["excerpt_snapshot"],
            row["publisher_type"], row["created_at"],
        ) for row in rows)

    def save_conversation_summary(
        self, session_id: str, owner_telegram_id: int, summary: str, through_message_id: int,
    ) -> bool:
        if not isinstance(summary, str) or len(summary.strip()) > 1200:
            raise ValueError("conversation summary exceeds the size limit")
        if type(through_message_id) is not int or through_message_id <= 0:
            raise ValueError("invalid summary message cursor")
        with self.db._lock, self.db.connection:
            session = self.db.connection.execute(
                """SELECT s.summary_through_message_id FROM chat_sessions s
                   JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND u.telegram_id=? AND s.status='active'""",
                (session_id, owner_telegram_id),
            ).fetchone()
            if session is None or through_message_id <= int(session["summary_through_message_id"]):
                return False
            message = self.db.connection.execute(
                "SELECT 1 FROM chat_messages WHERE id=? AND session_id=?",
                (through_message_id, session_id),
            ).fetchone()
            if message is None:
                return False
            cursor = self.db.connection.execute(
                """UPDATE chat_sessions SET conversation_summary=?,summary_through_message_id=?,updated_at=?
                   WHERE id=? AND user_id=(SELECT id FROM users WHERE telegram_id=?)
                     AND status='active' AND summary_through_message_id<?""",
                (summary.strip(), through_message_id, utc_now(), session_id, owner_telegram_id, through_message_id),
            )
            return cursor.rowcount == 1


def _session(row) -> ChatSession:
    return ChatSession(
        row["id"], int(row["owner_telegram_id"]), int(row["telegram_chat_id"]),
        int(row["thread_id"]), row["title"], row["answer_mode"], row["rag_mode"], row["status"],
        row["created_at"], row["updated_at"],
    )


def _message(row) -> ChatMessage:
    return ChatMessage(row["id"], row["session_id"], row["role"], row["content"], row["created_at"])


def _safe_web_source(source: WebSource) -> bool:
    try:
        parsed = urlsplit(source.url)
        return (
            parsed.scheme == "https" and bool(parsed.hostname) and not parsed.username and not parsed.password
            and len(source.url) <= 2048 and len(source.title) <= 300 and len(source.excerpt) <= 1800
            and source.publisher_type in {"official", "third_party"}
        )
    except (AttributeError, TypeError, ValueError):
        return False

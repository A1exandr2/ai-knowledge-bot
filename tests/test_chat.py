import sqlite3
from pathlib import Path

import pytest

from ai_knowledge_bot.ai import KnowledgeCandidate
from ai_knowledge_bot.chat import ChatRepository, WebSource
from ai_knowledge_bot.db import Database
from ai_knowledge_bot.knowledge import KnowledgeRepository
from ai_knowledge_bot.pending import PendingChatInputs
from ai_knowledge_bot.queue import JobQueue


def test_chat_migration_is_repeatable_and_preserves_existing_library(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    user_id = db.ensure_user(101)
    job_id = JobQueue(db).enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick")
    knowledge = KnowledgeRepository(db)
    knowledge.save_temporary_analysis(job_id, 101, [])
    db.connection.execute("INSERT INTO knowledge_categories(slug, name) VALUES ('qa', 'QA')")
    db.initialize()

    assert db.connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    assert db.connection.execute("SELECT count(*) FROM knowledge_categories").fetchone()[0] == 11
    assert db.connection.execute("SELECT count(*) FROM schema_migrations WHERE version=4").fetchone()[0] == 1
    assert db.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    db.close()


def test_chat_migration_applies_to_stage4_schema_copy_without_dropping_data(tmp_path):
    path = tmp_path / "stage4-copy.sqlite3"
    connection = sqlite3.connect(path)
    migration_dir = Path(__file__).parents[1] / "src/ai_knowledge_bot/migrations"
    connection.executescript((migration_dir / "001_initial.sql").read_text())
    connection.executescript((migration_dir / "002_job_metadata.sql").read_text())
    connection.executescript((migration_dir / "003_knowledge_library.sql").read_text())
    connection.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    connection.executemany(
        "INSERT INTO schema_migrations VALUES (?, '2026-11-24T00:00:00Z')", [(1,), (2,), (3,)],
    )
    connection.execute("INSERT INTO users(telegram_id,created_at) VALUES(101,'now')")
    connection.commit()
    connection.close()

    db = Database(path)
    db.initialize()

    assert db.connection.execute("SELECT telegram_id FROM users").fetchone()[0] == 101
    assert db.connection.execute("SELECT count(*) FROM knowledge_items").fetchone()[0] == 0
    assert db.connection.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()[-1][0] == 8
    assert db.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    db.close()


def test_rag_dedup_migration_is_repeatable_and_preserves_chat_rows(tmp_path):
    path = tmp_path / "dedup.sqlite3"
    db = Database(path)
    db.initialize()
    repository = ChatRepository(db)
    repository.create_session(101, "Docker", 9100)
    session = repository.get_session_by_topic(101, 9100, 101)
    first = repository.add_user_message_once(session.id, 101, "Docker question", 55)
    assert first is not None
    assert repository.add_user_message_once(session.id, 101, "Docker question", 55) is None
    assert [message.content for message in repository.list_messages(session.id, 101)] == ["Docker question"]
    db.initialize()
    assert db.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert db.connection.execute("SELECT count(*) FROM schema_migrations WHERE version=5").fetchone()[0] == 1
    assert db.connection.execute(
        "SELECT count(*) FROM pragma_index_list('chat_messages') WHERE name='chat_messages_telegram_update_idx'"
    ).fetchone()[0] == 1
    assert db.connection.execute("SELECT count(*) FROM chat_messages").fetchone()[0] == 1
    db.close()


def test_conversation_memory_migration_and_summary_are_persistent_owner_scoped_and_cascading(tmp_path):
    db = Database(tmp_path / "memory.sqlite3")
    db.initialize()
    repository = ChatRepository(db)
    session_id = repository.create_session(101, "Git", 9191)
    message_id = repository.add_message(session_id, 101, "user", "Как работать с git worktree?")

    assert db.connection.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 8
    assert repository.get_conversation_memory(session_id, 202) is None
    assert repository.save_conversation_summary(session_id, 202, "Чужая сводка", message_id) is False
    assert repository.save_conversation_summary(session_id, 101, "Пользователь обсуждает git worktree.", message_id)
    db.initialize()

    memory = repository.get_conversation_memory(session_id, 101)
    assert memory.summary == "Пользователь обсуждает git worktree."
    assert memory.summarized_through_message_id == message_id
    assert repository.get_messages_after(session_id, 101, 0)[0].id == message_id
    assert repository.get_messages_after(session_id, 202, 0) == ()
    assert repository.list_messages(session_id, 101)[0].content == "Как работать с git worktree?"

    db.close()
    db = Database(tmp_path / "memory.sqlite3")
    db.initialize()
    repository = ChatRepository(db)
    assert repository.get_conversation_memory(session_id, 101).summary.startswith("Пользователь")
    assert repository.delete_session(session_id, 101)
    assert db.connection.execute("SELECT count(*) FROM chat_messages").fetchone()[0] == 0
    db.close()


def test_chat_repository_is_owner_scoped_persistent_and_cascades_only_chat_history(tmp_path):
    path = tmp_path / "bot.sqlite3"
    db = Database(path)
    db.initialize()
    db.ensure_user(101)
    db.ensure_user(202)
    repo = ChatRepository(db)
    chat_id = repo.create_session(101, "Docker", 9001)
    other_chat = repo.create_session(202, "Other", 9002)
    user_message = repo.add_message(chat_id, 101, "user", "Как запустить Compose?")
    repo.add_message(chat_id, 101, "assistant", "Выполни docker compose up -d.")
    repo.add_message(other_chat, 202, "user", "Чужой диалог")

    assert repo.get_session(chat_id, 202) is None
    assert repo.list_sessions(202)[0].id == other_chat
    assert repo.get_session_by_topic(101, 9001, 101).id == chat_id
    assert repo.get_session_by_topic(101, 9001, 202) is None
    assert repo.list_messages(chat_id, 202) == ()
    assert [m.id for m in repo.list_messages(chat_id, 101)] == [user_message, 2]
    assert repo.rename_session(chat_id, 202, "Hijack") is False
    assert repo.rename_session(chat_id, 101, "Docker Compose") is True

    db.close()
    db = Database(path)
    db.initialize()
    repo = ChatRepository(db)
    assert repo.get_session(chat_id, 101).title == "Docker Compose"
    assert len(repo.list_messages(chat_id, 101)) == 2
    assert repo.delete_session(chat_id, 101) is True
    assert repo.delete_session(chat_id, 101) is False
    assert repo.list_messages(chat_id, 101) == ()
    assert repo.get_session(other_chat, 202) is not None
    assert db.connection.execute("SELECT count(*) FROM knowledge_items").fetchone()[0] == 0
    db.close()


def test_hybrid_mode_and_web_source_snapshots_are_persistent_and_owner_scoped(tmp_path):
    path = tmp_path / "hybrid.sqlite3"
    db = Database(path)
    db.initialize()
    repository = ChatRepository(db)
    session_id = repository.create_session(101, "Docker", 9901)
    assert repository.get_session(session_id, 101).rag_mode == "auto"
    assert repository.set_rag_mode(session_id, 101, "library")
    assert not repository.set_rag_mode(session_id, 202, "auto")
    message_id = repository.add_assistant_message(
        session_id, 101, "Ответ", (),
        (WebSource("Docker docs", "https://docs.docker.com/compose/", "compose docs", "official"),),
    )
    saved = db.connection.execute(
        "SELECT title_snapshot,source_url_snapshot,excerpt_snapshot,publisher_type FROM chat_message_web_sources WHERE message_id=?",
        (message_id,),
    ).fetchone()
    assert tuple(saved) == ("Docker docs", "https://docs.docker.com/compose/", "compose docs", "official")
    db.close()
    db = Database(path)
    db.initialize()
    assert ChatRepository(db).get_session(session_id, 101).rag_mode == "library"
    assert db.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    db.close()


def test_chat_source_snapshots_survive_knowledge_deletion_and_chat_deletion_cascades(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    owner = db.ensure_user(101)
    job_id = JobQueue(db).enqueue(owner, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick")
    knowledge = KnowledgeRepository(db)
    candidate = KnowledgeCandidate(
        kind="command", title="Docker Compose", body="docker compose up -d",
        video_start_sec=42, source_basis="transcript", confidence="high", needs_verification=False,
    )
    other_candidate = KnowledgeCandidate(
        kind="tip", title="Сохранённый совет", body="Оставить в библиотеке.",
        video_start_sec=50, source_basis="transcript", confidence="medium", needs_verification=False,
    )
    knowledge.save_temporary_analysis(job_id, 101, [candidate, other_candidate])
    first, second = knowledge.list_temporary_candidates(job_id, 101)
    item_id = knowledge.save_candidate(job_id, first.candidate_id, 101)
    preserved_item_id = knowledge.save_candidate(job_id, second.candidate_id, 101)

    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Docker", 9001)
    item = knowledge.get_knowledge(item_id, 101)
    chats.add_assistant_message(
        session_id, 101, "Запусти Compose.", ((item, "https://www.youtube.com/watch?v=abcdefghijk&t=42s"),),
    )
    assert knowledge.delete_knowledge(item_id, 101)
    source = db.connection.execute("SELECT * FROM chat_message_sources").fetchone()
    assert source["knowledge_item_id"] is None
    assert source["title_snapshot"] == "Docker Compose"
    assert source["video_start_sec_snapshot"] == 42
    assert chats.delete_session(session_id, 101)
    assert db.connection.execute("SELECT count(*) FROM chat_messages").fetchone()[0] == 0
    assert db.connection.execute("SELECT count(*) FROM chat_message_sources").fetchone()[0] == 0
    assert [item.id for item in knowledge.list_knowledge(101)] == [preserved_item_id]
    assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []
    db.close()


def test_chat_validates_title_role_message_size_and_unique_topic(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    db.ensure_user(101)
    repo = ChatRepository(db)
    chat_id = repo.create_session(101, "Docker", 42)
    with pytest.raises(ValueError):
        repo.create_session(101, "   ", 43)
    with pytest.raises(ValueError):
        repo.add_message(chat_id, 101, "system", "not allowed")
    with pytest.raises(ValueError):
        repo.add_message(chat_id, 101, "user", "x" * 20_001)
    with pytest.raises(ValueError):
        repo.create_session(101, "Duplicate topic", 42)
    db.close()


def test_first_ai_chat_can_be_created_before_any_video_job(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    chat_id = ChatRepository(db).create_session(101, "Первый чат", 44)
    assert ChatRepository(db).get_session(chat_id, 101).title == "Первый чат"
    db.close()


def test_chat_title_input_is_single_use_owner_bound_and_expires():
    now = [10.0]
    pending = PendingChatInputs(ttl_seconds=5, clock=lambda: now[0])
    pending.start(101, "rename", "chat-id")
    with pytest.raises(LookupError):
        pending.take(202)
    assert pending.take(101).session_id == "chat-id"
    pending.start(101, "create")
    now[0] += 6
    with pytest.raises(LookupError):
        pending.take(101)


def test_pending_chat_input_is_bound_to_origin_topic_and_new_topics_are_explicitly_allowed():
    pending = PendingChatInputs()
    pending.start(101, "rename", "session-id", source_thread_id=900)
    with pytest.raises(LookupError):
        pending.take(101, thread_id=901)
    assert pending.take(101, thread_id=900).session_id == "session-id"

    pending.start(101, "create")
    pending.allow_topic(101, 902)
    assert pending.take(101, thread_id=902).action == "create"

    pending.start(101, "create", source_thread_id=900)
    pending.allow_topic(101, 903)
    assert pending.take(101, thread_id=903).action == "create"

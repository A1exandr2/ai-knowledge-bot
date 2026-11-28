import sqlite3

import pytest

from ai_knowledge_bot.ai import KnowledgeCandidate
from ai_knowledge_bot.chat import ChatRepository, WebSource
from ai_knowledge_bot.db import Database
from ai_knowledge_bot.knowledge import KnowledgeRepository
from ai_knowledge_bot.queue import JobQueue
from ai_knowledge_bot.verification import VerificationReport, content_fingerprint
from scripts.sqlite_ops import (
    backup_database,
    prepare_production,
    restore_database,
    verify_database,
)


def _database_with_knowledge_and_test_chat(path):
    db = Database(path)
    db.initialize()
    user_id = db.ensure_user(123456)
    job_id = JobQueue(db).enqueue(
        user_id, "abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk", "quick",
        title="Docker example", channel="Example", duration_sec=120,
    )
    knowledge = KnowledgeRepository(db)
    knowledge.save_temporary_analysis(job_id, 123456, [KnowledgeCandidate(
        kind="command", title="Compose в фоне", body="docker compose up -d", video_start_sec=45,
        source_basis="transcript", confidence="high", needs_verification=False,
    )])
    candidate = knowledge.list_temporary_candidates(job_id, 123456)[0]
    item_id = knowledge.save_candidate(job_id, candidate.candidate_id, 123456)
    item = knowledge.get_knowledge(item_id, 123456)
    knowledge.save_verification(item_id, 123456, content_fingerprint(item), VerificationReport(
        "Docker Compose", "unknown", "unverified", True, "Часть сведений не подтверждена.", (), (), (),
    ))

    chats = ChatRepository(db)
    session_id = chats.create_session(123456, "Тестовый чат", 8765)
    chats.add_user_message_once(session_id, 123456, "Как запустить Compose?", 1001)
    chats.add_assistant_message(session_id, 123456, "docker compose up -d", [(item, item.video_url)], [
        WebSource("Docker docs", "https://docs.docker.com/compose/", "Compose source excerpt", "official"),
    ])
    chat_messages = chats.list_messages(session_id, 123456)
    chats.save_conversation_summary(session_id, 123456, "Обсуждался тестовый Compose чат.", chat_messages[-1].id)
    db.close()
    return item_id


def _connect_readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def test_prepare_production_keeps_library_reports_and_original_but_removes_chat_tree(tmp_path):
    source = tmp_path / "local.sqlite3"
    source_backup = tmp_path / "local-verified-backup.sqlite3"
    production = tmp_path / "production.sqlite3"
    item_id = _database_with_knowledge_and_test_chat(source)

    report = prepare_production(source, source_backup, production)

    assert report["checks"]["integrity_check"] == "ok"
    assert report["checks"]["foreign_key_check"] == []
    assert report["before"]["knowledge_items"] == report["after"]["knowledge_items"] == 1
    assert report["before"]["knowledge_categories"] == report["after"]["knowledge_categories"] == 10
    assert report["before"]["knowledge_verifications"] == report["after"]["knowledge_verifications"] == 1
    assert report["after"]["chat_sessions"] == 0
    assert report["removed_chat_tables"]
    assert all(count == 0 for count in report["after_chat_tables"].values())
    assert report["preserved_sha256"]["knowledge_items"]

    with _connect_readonly(source) as original, _connect_readonly(source_backup) as backup:
        assert original.execute("SELECT count(*) FROM chat_sessions").fetchone()[0] == 1
        assert original.execute("SELECT conversation_summary FROM chat_sessions").fetchone()[0]
        assert backup.execute("SELECT count(*) FROM chat_messages").fetchone()[0] == 2
    with _connect_readonly(production) as cleaned:
        assert cleaned.execute("SELECT count(*) FROM chat_sessions").fetchone()[0] == 0
        assert cleaned.execute("SELECT id FROM knowledge_items").fetchone()[0] == item_id
        assert cleaned.execute("SELECT count(*) FROM knowledge_verifications").fetchone()[0] == 1


def test_backup_restore_use_sqlite_backup_api_and_refuse_overwrite(tmp_path):
    source = tmp_path / "source.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    restored = tmp_path / "restored.sqlite3"
    _database_with_knowledge_and_test_chat(source)

    backup_report = backup_database(source, backup)
    restore_report = restore_database(backup, restored)

    assert backup_report["checks"]["integrity_check"] == "ok"
    assert restore_report["checks"]["foreign_key_check"] == []
    with _connect_readonly(restored) as db:
        assert db.execute("SELECT count(*) FROM knowledge_items").fetchone()[0] == 1

    with pytest.raises(FileExistsError):
        restore_database(backup, restored)
    with pytest.raises(ValueError, match="must be different"):
        backup_database(source, source)


def test_verify_database_reports_actual_foreign_key_damage(tmp_path):
    database = tmp_path / "foreign-key-damage.sqlite3"
    _database_with_knowledge_and_test_chat(database)
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("DELETE FROM chat_sessions")
        connection.execute("PRAGMA foreign_keys=ON")

    with pytest.raises(ValueError, match="foreign key"):
        verify_database(database)


def test_production_cleanup_refuses_non_cascading_chat_dependents(tmp_path):
    source = tmp_path / "local.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    production = tmp_path / "production.sqlite3"
    _database_with_knowledge_and_test_chat(source)
    with sqlite3.connect(source) as connection:
        connection.execute(
            "CREATE TABLE chat_audit (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL "
            "REFERENCES chat_sessions(id) ON DELETE RESTRICT)"
        )
        session_id = connection.execute("SELECT id FROM chat_sessions").fetchone()[0]
        connection.execute("INSERT INTO chat_audit(session_id) VALUES(?)", (session_id,))

    with pytest.raises(ValueError, match="does not cascade"):
        prepare_production(source, backup, production)

    assert backup.is_file()
    assert not production.exists()
    with _connect_readonly(source) as original:
        assert original.execute("SELECT count(*) FROM chat_sessions").fetchone()[0] == 1
        assert original.execute("SELECT count(*) FROM chat_audit").fetchone()[0] == 1

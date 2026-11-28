import pytest

from ai_knowledge_bot.ai import KnowledgeCandidate
from ai_knowledge_bot.db import Database
from ai_knowledge_bot.knowledge import (
    DEFAULT_CATEGORY,
    KnowledgeItem,
    KnowledgeRepository,
)
from ai_knowledge_bot.queue import JobQueue


def _job(db, telegram_id=123, video_id="abcdefghijk"):
    user_id = db.ensure_user(telegram_id)
    return JobQueue(db).enqueue(
        user_id,
        video_id,
        f"https://www.youtube.com/watch?v={video_id}",
        "quick",
        title="Demo video",
        channel="Demo channel",
        duration_sec=90,
    )


def _candidate(title="Find logs", *, body='find . -name "*.log"', timestamp=42, kind="command"):
    return KnowledgeCandidate(
        kind=kind,
        title=title,
        body=body,
        video_start_sec=timestamp,
        source_basis="both",
        confidence="high",
        needs_verification=False,
    )


def test_knowledge_migration_preserves_users_jobs_and_adds_categories(tmp_path):
    path = tmp_path / "bot.sqlite3"
    db = Database(path)
    db.initialize()
    _job(db)
    before = db.connection.execute("SELECT count(*) FROM jobs").fetchone()[0]

    db.initialize()
    repo = KnowledgeRepository(db)

    assert db.connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == before == 1
    assert DEFAULT_CATEGORY in {category.slug for category in repo.list_categories()}
    db.close()


def test_temporary_candidates_expire_and_do_not_store_transcripts(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    job_id = _job(db)
    repo = KnowledgeRepository(db)
    repo.save_temporary_analysis(job_id, 123, [_candidate()])

    [candidate] = repo.list_temporary_candidates(job_id, 123)
    stored = db.connection.execute(
        "SELECT findings_json FROM temporary_analyses WHERE job_id=?", (job_id,)
    ).fetchone()[0]
    assert candidate.title == "Find logs"
    assert "full transcript" not in stored
    assert "ocr_frame_dump" not in stored
    db.connection.execute("UPDATE temporary_analyses SET expires_at='2000-01-01T00:00:00Z'")
    assert repo.cleanup_expired_analyses() == 1
    assert repo.list_temporary_candidates(job_id, 123) == ()
    db.close()


def test_only_selected_candidate_is_saved_and_duplicate_click_is_idempotent(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    job_id = _job(db)
    repo = KnowledgeRepository(db)
    repo.save_temporary_analysis(job_id, 123, [_candidate("cp file"), _candidate("grep logs")])
    first, second = repo.list_temporary_candidates(job_id, 123)

    saved_id = repo.save_candidate(job_id, first.candidate_id, 123)
    duplicate_id = repo.save_candidate(job_id, first.candidate_id, 123)

    assert saved_id == duplicate_id
    assert [item.title for item in repo.list_knowledge(123)] == ["cp file"]
    assert repo.get_candidate_was_saved(job_id, second.candidate_id, 123) is False
    db.close()


def test_bulk_save_persists_exactly_selected_candidates(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    job_id = _job(db)
    repo = KnowledgeRepository(db)
    repo.save_temporary_analysis(job_id, 123, [_candidate("cp"), _candidate("find"), _candidate("grep")])
    candidates = repo.list_temporary_candidates(job_id, 123)

    saved = repo.save_candidates(job_id, [candidates[0].candidate_id, candidates[2].candidate_id], 123)

    assert len(saved) == 2
    assert {item.title for item in repo.list_knowledge(123)} == {"cp", "grep"}
    db.close()


@pytest.mark.parametrize(
    ("title", "body", "kind", "expected"),
    [
        ("Dockerfile для Python-сервиса", "Собрать Docker Compose образ", "instruction", "docker-kubernetes"),
        ("Настроить GitHub Actions", "CI/CD workflow для сборки", "instruction", "ci-cd"),
        ("MCP в Codex Skills", "Подключить MCP server к Codex", "tip", "codex-skills"),
        ("Команды для терминала", "Использовать chmod и grep в Linux", "command", "linux"),
    ],
)
def test_single_save_suggests_category_from_candidate_content(tmp_path, title, body, kind, expected):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    job_id = _job(db)
    repo = KnowledgeRepository(db)
    repo.save_temporary_analysis(job_id, 123, [_candidate(title, body=body, kind=kind)])
    [candidate] = repo.list_temporary_candidates(job_id, 123)

    item_id = repo.save_candidate(job_id, candidate.candidate_id, 123)

    assert repo.get_knowledge(item_id, 123).category == expected
    db.close()


def test_bulk_save_suggests_each_category_and_explicit_choice_wins(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    job_id = _job(db)
    repo = KnowledgeRepository(db)
    repo.save_temporary_analysis(job_id, 123, [
        _candidate("Dockerfile", body="Build with Docker Compose", kind="instruction"),
        _candidate("Linux commands", body="Use grep and chmod", kind="command"),
    ])
    candidates = repo.list_temporary_candidates(job_id, 123)

    saved = repo.save_candidates(job_id, [item.candidate_id for item in candidates], 123)
    assert [repo.get_knowledge(item_id, 123).category for item_id in saved] == [
        "docker-kubernetes", "linux",
    ]

    override_id = repo.save_candidate(job_id, candidates[0].candidate_id, 123, "ci-cd")
    assert repo.get_knowledge(override_id, 123).category == "docker-kubernetes"
    assert repo.update_knowledge(saved[0], 123, category="ci-cd")
    assert repo.get_knowledge(saved[0], 123).category == "ci-cd"
    db.close()


def test_records_are_owner_scoped_and_can_be_edited_and_deleted(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    job_id = _job(db)
    repo = KnowledgeRepository(db)
    repo.save_temporary_analysis(job_id, 123, [_candidate()])
    [candidate] = repo.list_temporary_candidates(job_id, 123)
    item_id = repo.save_candidate(job_id, candidate.candidate_id, 123)

    assert repo.get_knowledge(item_id, 456) is None
    assert repo.update_knowledge(item_id, 456, title="stolen") is False
    assert repo.delete_knowledge(item_id, 456) is False
    assert repo.update_knowledge(item_id, 123, title="Updated", category=DEFAULT_CATEGORY)
    assert repo.get_knowledge(item_id, 123).title == "Updated"
    assert repo.delete_knowledge(item_id, 123) is True
    assert repo.get_knowledge(item_id, 123) is None
    db.close()


def test_invalid_candidate_fields_are_rejected(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    job_id = _job(db)
    repo = KnowledgeRepository(db)
    with pytest.raises(ValueError):
        repo.save_temporary_analysis(job_id, 123, [KnowledgeCandidate(
            kind="shell", title="x", body="y", video_start_sec=-1,
            source_basis="frame", confidence="high", needs_verification=False,
        )])
    db.close()


def test_library_pagination_and_category_filter_are_owner_scoped(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    first_job = _job(db)
    second_job = _job(db, video_id="lmnopqrstuv")
    repo = KnowledgeRepository(db)
    repo.save_temporary_analysis(first_job, 123, [_candidate("Linux find")])
    repo.save_temporary_analysis(second_job, 123, [_candidate("Docker logs", kind="tool")])
    for job_id in (first_job, second_job):
        candidate = repo.list_temporary_candidates(job_id, 123)[0]
        category = "linux" if job_id == first_job else "docker-kubernetes"
        repo.save_candidate(job_id, candidate.candidate_id, 123, category)

    assert len(repo.list_knowledge(123, limit=1)) == 1
    assert [item.category for item in repo.list_knowledge(123, category="linux")] == ["linux"]
    assert repo.list_knowledge(456) == ()
    db.close()


@pytest.mark.parametrize(
    ("title", "body", "tags", "query"),
    [
        ("Команда поиска", "Использовать grep по логам", ("Linux",), "поиска логам"),
        ("Codex MCP setup", "Configure the local server", ("tools",), "Codex MCP"),
        ("Python utility", "A script for parsing files", ("automation",), "automation"),
    ],
)
def test_fts_search_matches_russian_english_and_tags(tmp_path, title, body, tags, query):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    job_id = _job(db)
    repo = KnowledgeRepository(db)
    repo.save_temporary_analysis(job_id, 123, [_candidate(title)])
    candidate = repo.list_temporary_candidates(job_id, 123)[0]
    item_id = repo.save_candidate(job_id, candidate.candidate_id, 123)
    repo.update_knowledge(item_id, 123, body=body, tags=tags)

    assert [item.id for item in repo.search_knowledge(123, query)] == [item_id]
    assert repo.search_knowledge(456, query) == ()
    db.close()


def test_fts_search_returns_empty_for_blank_or_unmatched_query(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    assert KnowledgeRepository(db).search_knowledge(123, "   ") == ()
    assert KnowledgeRepository(db).search_knowledge(123, "no matching record") == ()
    db.close()


def test_generated_prompt_can_be_saved_explicitly_with_source_metadata(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    job_id = _job(db)
    repo = KnowledgeRepository(db)
    repo.save_temporary_analysis(job_id, 123, [_candidate("Docker setup", timestamp=120, kind="instruction")])
    candidate = repo.list_temporary_candidates(job_id, 123)[0]
    source = KnowledgeItem(
        candidate.candidate_id, candidate.title, candidate.kind, candidate.body, "other", (),
        candidate.video_id, candidate.video_title, candidate.video_url, candidate.video_start_sec,
        None, "speech", "high", False, "", "", False,
    )

    saved_id = repo.save_generated_prompt(123, source, "Docker prompt", "## Цель\nReview safely.")

    saved = repo.get_knowledge(saved_id, 123)
    assert saved is not None
    assert saved.kind == "prompt"
    assert saved.video_id == candidate.video_id
    assert saved.video_start_sec == 120
    assert saved.body == "## Цель\nReview safely."
    db.close()

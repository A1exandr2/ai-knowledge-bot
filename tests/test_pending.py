import pytest

from ai_knowledge_bot.pending import PendingChoices
from ai_knowledge_bot.youtube import VideoMetadata


def metadata():
    return VideoMetadata("abcdefghijk", "https://youtu.be/abcdefghijk", "Demo", "Channel", 60)


def test_pending_choice_is_bound_to_user_and_single_use():
    choices = PendingChoices(ttl_seconds=60)
    token = choices.create(42, metadata())

    with pytest.raises(PermissionError):
        choices.take(token, 43)
    assert choices.take(token, 42).title == "Demo"
    with pytest.raises(LookupError):
        choices.take(token, 42)


def test_expired_pending_choice_is_rejected():
    clock = [0.0]
    choices = PendingChoices(ttl_seconds=10, clock=lambda: clock[0])
    token = choices.create(42, metadata())
    clock[0] = 11.0

    with pytest.raises(LookupError):
        choices.take(token, 42)


def test_pending_library_view_tracks_owner_selection_and_rejects_stale_tokens():
    from ai_knowledge_bot.pending import PendingLibraryViews

    pending = PendingLibraryViews(ttl_seconds=60, clock=lambda: 100)
    token = pending.create(123, 44, ["a" * 16, "b" * 16])
    assert pending.toggle(token, 123, "a" * 16) is True
    assert pending.get(token, 123).selected == frozenset({"a" * 16})
    with pytest.raises(PermissionError):
        pending.get(token, 456)
    with pytest.raises(LookupError):
        pending.toggle(token, 123, "c" * 16)
    expired = PendingLibraryViews(ttl_seconds=60, clock=lambda: 161)
    with pytest.raises(LookupError):
        expired.get(token, 123)


def test_pending_library_input_is_single_use_and_owner_bound():
    from ai_knowledge_bot.pending import PendingLibraryInput

    pending = PendingLibraryInput(ttl_seconds=60, clock=lambda: 100)
    pending.start(123, "search")
    with pytest.raises(LookupError):
        pending.take(456)
    assert pending.take(123).action == "search"
    with pytest.raises(LookupError):
        pending.take(123)


def test_pending_library_search_is_owner_bound_and_keeps_query_for_pagination():
    from ai_knowledge_bot.pending import PendingLibrarySearches

    searches = PendingLibrarySearches(clock=lambda: 100)
    token = searches.create(123, "Codex MCP")
    state = searches.get(token, 123)
    assert state.query == "Codex MCP"
    searches.set_category(token, 123, "codex-skills")
    assert searches.get(token, 123).category == "codex-skills"
    with pytest.raises(PermissionError):
        searches.get(token, 456)


def test_pending_exports_are_owner_bound_single_use_and_size_limited():
    from ai_knowledge_bot.exports import ExportArtifact
    from ai_knowledge_bot.pending import PendingExports

    pending = PendingExports(clock=lambda: 100)
    token = pending.create(123, ExportArtifact("SKILL.md", b"content"))
    with pytest.raises(PermissionError):
        pending.take(token, 456)
    assert pending.take(token, 123).data == b"content"
    with pytest.raises(LookupError):
        pending.take(token, 123)
    with pytest.raises(ValueError):
        pending.create(123, ExportArtifact("large.md", b"x" * (2_000_001)))
    with pytest.raises(ValueError):
        pending.create(123, ExportArtifact("../escape.md", b"content"))


def test_pending_export_expires():
    from ai_knowledge_bot.exports import ExportArtifact
    from ai_knowledge_bot.pending import PendingExports

    clock = [0.0]
    pending = PendingExports(ttl_seconds=5, clock=lambda: clock[0])
    token = pending.create(123, ExportArtifact("result.md", b"content"))
    clock[0] = 6.0
    with pytest.raises(LookupError):
        pending.take(token, 123)

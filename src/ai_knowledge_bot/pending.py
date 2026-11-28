"""Short-lived, owner-bound mode choices for Telegram callbacks."""

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

from ai_knowledge_bot.youtube import VideoMetadata


@dataclass(frozen=True)
class PendingChoice:
    owner_id: int
    metadata: VideoMetadata
    expires_at: float


@dataclass(frozen=True)
class LibraryView:
    owner_id: int
    job_id: int
    candidate_ids: tuple[str, ...]
    selected: frozenset[str]
    expires_at: float


@dataclass(frozen=True)
class LibraryInput:
    owner_id: int
    action: str
    item_id: str | None
    expires_at: float


@dataclass(frozen=True)
class LibrarySearch:
    owner_id: int
    query: str
    category: str | None
    expires_at: float


@dataclass(frozen=True)
class PendingExport:
    owner_id: int
    artifact: object
    save_context: object | None
    expires_at: float


class PendingExports:
    """Small, short-lived in-memory exports bound to their Telegram owner."""

    def __init__(self, ttl_seconds: int = 900, clock: Callable[[], float] = time.monotonic):
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._exports: dict[str, PendingExport] = {}

    def create(self, owner_id: int, artifact: object, save_context: object | None = None) -> str:
        filename = getattr(artifact, "filename", "")
        data = getattr(artifact, "data", b"")
        if (not isinstance(filename, str) or not filename or filename in {".", ".."}
                or "/" in filename or "\\" in filename or not isinstance(data, bytes)
                or len(data) > 2_000_000):
            raise ValueError("invalid or oversized export")
        self._remove_expired()
        if len(self._exports) >= 20:
            raise ValueError("too many pending exports")
        token = secrets.token_urlsafe(6)
        self._exports[token] = PendingExport(owner_id, artifact, save_context, self.clock() + self.ttl_seconds)
        return token

    def take(self, token: str, owner_id: int) -> object:
        return self.take_entry(token, owner_id).artifact

    def take_entry(self, token: str, owner_id: int) -> PendingExport:
        entry = self._exports.get(token)
        if entry is None or entry.expires_at <= self.clock():
            self._exports.pop(token, None)
            raise LookupError("export expired")
        if entry.owner_id != owner_id:
            raise PermissionError("export belongs to another user")
        del self._exports[token]
        return entry

    def _remove_expired(self) -> None:
        now = self.clock()
        self._exports = {key: value for key, value in self._exports.items() if value.expires_at > now}


class PendingLibraryViews:
    """Short-lived owner-bound state for finding selection callbacks."""

    def __init__(self, ttl_seconds: int = 1800, clock: Callable[[], float] = time.monotonic):
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._views: dict[str, LibraryView] = {}

    def create(self, owner_id: int, job_id: int, candidate_ids: list[str]) -> str:
        if not 0 < len(candidate_ids) <= 10 or len(set(candidate_ids)) != len(candidate_ids):
            raise ValueError("invalid candidate list")
        token = secrets.token_urlsafe(6)
        self._views[token] = LibraryView(
            owner_id, job_id, tuple(candidate_ids), frozenset(), self.clock() + self.ttl_seconds,
        )
        self._remove_expired()
        return token

    def get(self, token: str, owner_id: int) -> LibraryView:
        view = self._views.get(token)
        if view is None or view.expires_at <= self.clock():
            self._views.pop(token, None)
            raise LookupError("library view expired")
        if view.owner_id != owner_id:
            raise PermissionError("library view belongs to another user")
        return view

    def toggle(self, token: str, owner_id: int, candidate_id: str) -> bool:
        view = self.get(token, owner_id)
        if candidate_id not in view.candidate_ids:
            raise LookupError("candidate is not part of this view")
        selected = set(view.selected)
        if candidate_id in selected:
            selected.remove(candidate_id)
            is_selected = False
        else:
            selected.add(candidate_id)
            is_selected = True
        self._views[token] = LibraryView(
            view.owner_id, view.job_id, view.candidate_ids, frozenset(selected), view.expires_at,
        )
        return is_selected

    def _remove_expired(self) -> None:
        now = self.clock()
        self._views = {key: value for key, value in self._views.items() if value.expires_at > now}


class PendingLibraryInput:
    """Single-use, expiring text-entry state for owner library actions."""

    def __init__(self, ttl_seconds: int = 600, clock: Callable[[], float] = time.monotonic):
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._inputs: dict[int, LibraryInput] = {}

    def start(self, owner_id: int, action: str, item_id: str | None = None) -> None:
        if action not in {"search", "edit_title", "edit_body"}:
            raise ValueError("unsupported library input action")
        self._inputs[owner_id] = LibraryInput(owner_id, action, item_id, self.clock() + self.ttl_seconds)

    def take(self, owner_id: int) -> LibraryInput:
        entry = self._inputs.get(owner_id)
        if entry is None or entry.expires_at <= self.clock():
            self._inputs.pop(owner_id, None)
            raise LookupError("library input expired")
        del self._inputs[owner_id]
        return entry


@dataclass(frozen=True)
class ChatInput:
    owner_id: int
    action: str
    session_id: str | None
    expires_at: float
    source_thread_id: int | None = None
    allowed_thread_ids: tuple[int, ...] = ()


class PendingChatInputs:
    """Single-use owner-bound title input for chat create/rename actions."""

    def __init__(self, ttl_seconds: int = 600, clock: Callable[[], float] = time.monotonic):
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._inputs: dict[int, ChatInput] = {}

    def start(
        self, owner_id: int, action: str, session_id: str | None = None,
        *, source_thread_id: int | None = None, allowed_thread_ids: tuple[int, ...] = (),
    ) -> None:
        if action not in {"create", "rename"} or (action == "rename" and not session_id):
            raise ValueError("unsupported chat input action")
        self._inputs[owner_id] = ChatInput(
            owner_id, action, session_id, self.clock() + self.ttl_seconds,
            source_thread_id, allowed_thread_ids,
        )

    def peek(self, owner_id: int) -> ChatInput | None:
        entry = self._inputs.get(owner_id)
        if entry is not None and entry.expires_at <= self.clock():
            self._inputs.pop(owner_id, None)
            return None
        return entry

    def allow_topic(self, owner_id: int, thread_id: int) -> None:
        entry = self.peek(owner_id)
        if entry is None or entry.action != "create":
            return
        if type(thread_id) is not int or thread_id <= 0:
            return
        if thread_id not in entry.allowed_thread_ids:
            self._inputs[owner_id] = ChatInput(
                entry.owner_id, entry.action, entry.session_id, entry.expires_at,
                entry.source_thread_id, (*entry.allowed_thread_ids, thread_id),
            )

    def take(self, owner_id: int, *, thread_id: int | None = None) -> ChatInput:
        entry = self.peek(owner_id)
        if entry is None:
            raise LookupError("chat input expired")
        if entry.action == "create":
            allowed = thread_id is None or thread_id == entry.source_thread_id or thread_id in entry.allowed_thread_ids
        elif entry.source_thread_id is not None:
            allowed = thread_id == entry.source_thread_id
        else:
            allowed = thread_id is None
        if not allowed:
            raise LookupError("chat input belongs to another topic")
        del self._inputs[owner_id]
        return entry


class PendingLibrarySearches:
    """Temporary search state used only to paginate/filter bounded results."""

    def __init__(self, ttl_seconds: int = 1800, clock: Callable[[], float] = time.monotonic):
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._searches: dict[str, LibrarySearch] = {}

    def create(self, owner_id: int, query: str) -> str:
        query = query.strip()
        if not query or len(query) > 300:
            raise ValueError("search query is invalid")
        token = secrets.token_urlsafe(6)
        self._searches[token] = LibrarySearch(owner_id, query, None, self.clock() + self.ttl_seconds)
        self._remove_expired()
        return token

    def get(self, token: str, owner_id: int) -> LibrarySearch:
        search = self._searches.get(token)
        if search is None or search.expires_at <= self.clock():
            self._searches.pop(token, None)
            raise LookupError("search expired")
        if search.owner_id != owner_id:
            raise PermissionError("search belongs to another user")
        return search

    def set_category(self, token: str, owner_id: int, category: str | None) -> None:
        search = self.get(token, owner_id)
        self._searches[token] = LibrarySearch(
            search.owner_id, search.query, category, search.expires_at,
        )

    def _remove_expired(self) -> None:
        now = self.clock()
        self._searches = {key: value for key, value in self._searches.items() if value.expires_at > now}


class PendingChoices:
    def __init__(self, ttl_seconds: int = 900, clock: Callable[[], float] = time.monotonic):
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._choices: dict[str, PendingChoice] = {}

    def create(self, owner_id: int, metadata: VideoMetadata) -> str:
        self._remove_expired()
        token = secrets.token_urlsafe(8)
        self._choices[token] = PendingChoice(owner_id, metadata, self.clock() + self.ttl_seconds)
        return token

    def take(self, token: str, owner_id: int) -> VideoMetadata:
        choice = self._choices.get(token)
        if choice is None or choice.expires_at <= self.clock():
            self._choices.pop(token, None)
            raise LookupError("selection expired")
        if choice.owner_id != owner_id:
            raise PermissionError("selection belongs to another user")
        del self._choices[token]
        return choice.metadata

    def discard(self, token: str, owner_id: int) -> None:
        self.take(token, owner_id)

    def _remove_expired(self) -> None:
        now = self.clock()
        self._choices = {key: value for key, value in self._choices.items() if value.expires_at > now}

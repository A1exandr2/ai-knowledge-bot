"""Owner-scoped, manually curated knowledge storage."""

import hashlib
import json
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ai_knowledge_bot.ai import KnowledgeCandidate
from ai_knowledge_bot.db import Database
from ai_knowledge_bot.time_utils import utc_now

DEFAULT_CATEGORY = "other"
ANALYSIS_TTL_SECONDS = 48 * 60 * 60
_MAX_TAGS = 20
_MAX_TAG_LENGTH = 64
_KIND_MAP = {
    "command": "command",
    "instruction": "instruction",
    "prompt": "prompt",
    "tool": "tool",
    "tip": "tip",
    "idea": "skill_idea",
}
_SOURCE_MAP = {"transcript": "speech", "frame": "frame", "both": "combined"}
_CATEGORY_RULES = (
    ("codex-skills", re.compile(r"\b(?:codex\s+skills?|skills?\s+(?:for|в)\s+codex|mcp\s+(?:в|in)\s+codex|codex\s+mcp)\b", re.IGNORECASE)),
    ("docker-kubernetes", re.compile(r"\b(?:dockerfile|docker(?:\s+compose|-compose)?|kubernetes|k8s)\b", re.IGNORECASE)),
    ("ci-cd", re.compile(r"\b(?:github\s+actions|jenkins|ci\s*/\s*cd|pipeline|workflow)\b", re.IGNORECASE)),
    ("security", re.compile(r"\b(?:security|безопасност|auth|authentication|шифрован|encryption)\b", re.IGNORECASE)),
    ("python-development", re.compile(r"\b(?:python|pytest|ruff|fastapi|django)\b", re.IGNORECASE)),
    ("linux", re.compile(r"\b(?:linux|bash|shell|terminal|терминал|chmod|chown|grep|find|\bcp\b|\bmv\b|\brm\b|\bcat\b|\bsed\b|\bawk\b)\b", re.IGNORECASE)),
    ("ai-llm", re.compile(r"\b(?:llm|chatgpt|openai|language model|языковая модель)\b", re.IGNORECASE)),
    ("automation", re.compile(r"\b(?:automation|автоматизац|automate)\w*\b", re.IGNORECASE)),
)


def suggest_category(title: str, body: str, kind: str) -> str:
    """Suggest a library category using local rules; this never edits saved items."""
    content = f"{title}\n{body}"
    for category, pattern in _CATEGORY_RULES:
        if pattern.search(content):
            return category
    if kind == "command":
        return "linux"
    return DEFAULT_CATEGORY


@dataclass(frozen=True)
class KnowledgeCategory:
    slug: str
    name: str


@dataclass(frozen=True)
class TemporaryCandidate:
    candidate_id: str
    title: str
    kind: str
    body: str
    video_id: str
    video_title: str
    video_url: str
    video_start_sec: int | None
    source_basis: str
    confidence: str
    needs_verification: bool
    saved: bool


@dataclass(frozen=True)
class KnowledgeItem:
    id: str
    title: str
    kind: str
    body: str
    category: str
    tags: tuple[str, ...]
    video_id: str
    video_title: str
    video_url: str
    video_start_sec: int | None
    video_end_sec: int | None
    source_basis: str
    confidence: str
    needs_verification: bool
    created_at: str
    updated_at: str
    favourite: bool


class KnowledgeRepository:
    def __init__(self, db: Database):
        self.db = db

    def list_categories(self) -> tuple[KnowledgeCategory, ...]:
        rows = self.db.connection.execute(
            "SELECT slug, name FROM knowledge_categories WHERE active=1 ORDER BY sort_order, slug"
        ).fetchall()
        return tuple(KnowledgeCategory(row["slug"], row["name"]) for row in rows)

    def save_temporary_analysis(
        self, job_id: int, telegram_id: int, candidates: Iterable[KnowledgeCandidate], *,
        ttl_seconds: int = ANALYSIS_TTL_SECONDS,
    ) -> None:
        if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 7 * 24 * 60 * 60:
            raise ValueError("temporary analysis TTL is out of bounds")
        now = datetime.now(UTC)
        with self.db._lock, self.db.connection:
            job = self.db.connection.execute(
                """SELECT j.user_id, j.youtube_id, j.url, j.title, u.telegram_id
                   FROM jobs j JOIN users u ON u.id=j.user_id WHERE j.id=?""", (job_id,),
            ).fetchone()
            if job is None or job["telegram_id"] != telegram_id:
                raise LookupError("job not found")
            title = (job["title"] or job["youtube_id"])[:300]
            packed = []
            for index, candidate in enumerate(candidates):
                self._validate_candidate(candidate)
                candidate_id = hashlib.sha256(f"{job_id}:{index}".encode()).hexdigest()[:16]
                packed.append({
                    "candidate_id": candidate_id,
                    "kind": candidate.kind,
                    "title": candidate.title.strip(),
                    "body": candidate.body.strip(),
                    "video_start_sec": candidate.video_start_sec,
                    "source_basis": candidate.source_basis,
                    "confidence": candidate.confidence,
                    "needs_verification": candidate.needs_verification,
                })
            payload = json.dumps(packed, ensure_ascii=False, separators=(",", ":"))
            if len(payload) > 65536:
                raise ValueError("temporary findings exceed the storage limit")
            self.db.connection.execute(
                """INSERT INTO temporary_analyses
                   (job_id, user_id, youtube_id, video_title, video_url, findings_json, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(job_id) DO UPDATE SET user_id=excluded.user_id,
                     youtube_id=excluded.youtube_id, video_title=excluded.video_title,
                     video_url=excluded.video_url, findings_json=excluded.findings_json,
                     created_at=excluded.created_at, expires_at=excluded.expires_at""",
                (job_id, job["user_id"], job["youtube_id"], title, job["url"], payload,
                 now.isoformat(timespec="seconds"), (now + timedelta(seconds=ttl_seconds)).isoformat(timespec="seconds")),
            )

    def list_temporary_candidates(self, job_id: int, telegram_id: int) -> tuple[TemporaryCandidate, ...]:
        self.cleanup_expired_analyses()
        with self.db._lock:
            row = self.db.connection.execute(
                """SELECT a.*, u.telegram_id FROM temporary_analyses a
                   JOIN users u ON u.id=a.user_id WHERE a.job_id=? AND u.telegram_id=? AND a.expires_at>?""",
                (job_id, telegram_id, utc_now()),
            ).fetchone()
            if row is None:
                return ()
            items = json.loads(row["findings_json"])
            saved = {
                found[0] for found in self.db.connection.execute(
                    "SELECT source_candidate_id FROM knowledge_items WHERE user_id=? AND source_candidate_id IS NOT NULL",
                    (row["user_id"],),
                )
            }
            return tuple(self._candidate_from_payload(item, row, item["candidate_id"] in saved) for item in items)

    def get_temporary_candidate(self, job_id: int, candidate_id: str, telegram_id: int) -> TemporaryCandidate | None:
        return next((candidate for candidate in self.list_temporary_candidates(job_id, telegram_id)
                     if candidate.candidate_id == candidate_id), None)

    def save_candidate(self, job_id: int, candidate_id: str, telegram_id: int, category: str | None = None) -> str:
        return self.save_candidates(job_id, [candidate_id], telegram_id, category)[0]

    def save_candidates(
        self, job_id: int, candidate_ids: Iterable[str], telegram_id: int,
        category: str | None = None,
    ) -> tuple[str, ...]:
        identifiers = tuple(dict.fromkeys(candidate_ids))
        if not identifiers or len(identifiers) > 20 or any(not re.fullmatch(r"[0-9a-f]{16}", item) for item in identifiers):
            raise ValueError("invalid candidate selection")
        if category is not None and not re.fullmatch(r"[a-z0-9-]{1,40}", category):
            raise ValueError("invalid category")
        with self.db._lock, self.db.connection:
            if category is not None:
                category_row = self.db.connection.execute(
                    "SELECT slug FROM knowledge_categories WHERE slug=? AND active=1", (category,),
                ).fetchone()
                if category_row is None:
                    raise ValueError("unknown category")
            row = self.db.connection.execute(
                """SELECT a.*, u.telegram_id FROM temporary_analyses a
                   JOIN users u ON u.id=a.user_id WHERE a.job_id=? AND u.telegram_id=? AND a.expires_at>?""",
                (job_id, telegram_id, utc_now()),
            ).fetchone()
            if row is None:
                raise LookupError("analysis expired or not found")
            payload = json.loads(row["findings_json"])
            by_id = {item["candidate_id"]: item for item in payload}
            if any(item_id not in by_id for item_id in identifiers):
                raise LookupError("candidate not found")
            result = []
            for item_id in identifiers:
                existing = self.db.connection.execute(
                    "SELECT id FROM knowledge_items WHERE user_id=? AND source_candidate_id=?",
                    (row["user_id"], item_id),
                ).fetchone()
                if existing:
                    result.append(existing["id"])
                    continue
                item = by_id[item_id]
                self._validate_payload(item)
                selected_category = category or suggest_category(item["title"], item["body"], item["kind"])
                identifier = str(uuid.uuid4())
                timestamp = item["video_start_sec"]
                if item["needs_verification"] or item["confidence"] == "low":
                    timestamp = None
                now = utc_now()
                self.db.connection.execute(
                    """INSERT INTO knowledge_items
                       (id, user_id, title, kind, body, category_slug, youtube_id, video_title, source_url,
                        video_start_sec, source_basis, confidence, needs_verification, source_candidate_id,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (identifier, row["user_id"], item["title"], _KIND_MAP[item["kind"]], item["body"], selected_category,
                     row["youtube_id"], row["video_title"], row["video_url"], timestamp,
                     _SOURCE_MAP[item["source_basis"]], item["confidence"], int(item["needs_verification"]),
                     item_id, now, now),
                )
                result.append(identifier)
            return tuple(result)

    def get_candidate_was_saved(self, job_id: int, candidate_id: str, telegram_id: int) -> bool:
        candidate = self.get_temporary_candidate(job_id, candidate_id, telegram_id)
        return bool(candidate and candidate.saved)

    def cleanup_expired_analyses(self) -> int:
        with self.db._lock, self.db.connection:
            cursor = self.db.connection.execute(
                "DELETE FROM temporary_analyses WHERE expires_at<=?", (utc_now(),),
            )
            return cursor.rowcount

    def list_knowledge(
        self, telegram_id: int, *, category: str | None = None, limit: int = 20, offset: int = 0,
    ) -> tuple[KnowledgeItem, ...]:
        if not 1 <= limit <= 50 or offset < 0:
            raise ValueError("invalid pagination")
        query = """SELECT k.*, c.name AS category_name FROM knowledge_items k
                   JOIN users u ON u.id=k.user_id JOIN knowledge_categories c ON c.slug=k.category_slug
                   WHERE u.telegram_id=?"""
        params: list[object] = [telegram_id]
        if category is not None:
            query += " AND k.category_slug=?"
            params.append(category)
        query += " ORDER BY k.created_at DESC, k.id LIMIT ? OFFSET ?"
        params.extend((limit, offset))
        with self.db._lock:
            return tuple(self._item(row) for row in self.db.connection.execute(query, params))

    def list_needs_verification(self, telegram_id: int, *, limit: int = 11, offset: int = 0) -> tuple[KnowledgeItem, ...]:
        if not 1 <= limit <= 50 or offset < 0:
            raise ValueError("invalid pagination")
        with self.db._lock:
            rows = self.db.connection.execute(
                """SELECT k.*, c.name AS category_name FROM knowledge_items k
                   JOIN users u ON u.id=k.user_id JOIN knowledge_categories c ON c.slug=k.category_slug
                   WHERE u.telegram_id=? AND (k.needs_verification=1 OR k.confidence='low')
                   ORDER BY k.updated_at DESC, k.id LIMIT ? OFFSET ?""",
                (telegram_id, limit, offset),
            ).fetchall()
        return tuple(self._item(row) for row in rows)

    def search_knowledge(
        self, telegram_id: int, query: str, *, category: str | None = None,
        limit: int = 20, offset: int = 0,
    ) -> tuple[KnowledgeItem, ...]:
        if not 1 <= limit <= 50 or offset < 0:
            raise ValueError("invalid pagination")
        if not isinstance(query, str) or len(query) > 300:
            raise ValueError("search query is too long")
        terms = tuple(dict.fromkeys(re.findall(r"[\w]+", query, flags=re.UNICODE)))[:12]
        if not terms:
            return ()
        match_query = " OR ".join(f'"{term}"' for term in terms)
        sql = """SELECT k.*, c.name AS category_name FROM knowledge_fts f
                 JOIN knowledge_items k ON k.id=f.item_id
                 JOIN users u ON u.id=k.user_id
                 JOIN knowledge_categories c ON c.slug=k.category_slug
                 WHERE knowledge_fts MATCH ? AND u.telegram_id=?"""
        params: list[object] = [match_query, telegram_id]
        if category is not None:
            if not re.fullmatch(r"[a-z0-9-]{1,40}", category):
                raise ValueError("invalid category")
            sql += " AND k.category_slug=?"
            params.append(category)
        sql += " ORDER BY bm25(knowledge_fts), k.updated_at DESC, k.id LIMIT ? OFFSET ?"
        params.extend((limit, offset))
        with self.db._lock:
            return tuple(self._item(row) for row in self.db.connection.execute(sql, params))

    def get_knowledge(self, item_id: str, telegram_id: int) -> KnowledgeItem | None:
        with self.db._lock:
            row = self.db.connection.execute(
                """SELECT k.*, c.name AS category_name FROM knowledge_items k
                   JOIN users u ON u.id=k.user_id JOIN knowledge_categories c ON c.slug=k.category_slug
                   WHERE k.id=? AND u.telegram_id=?""", (item_id, telegram_id),
            ).fetchone()
            return self._item(row) if row else None

    def find_related_knowledge(
        self, item_id: str, telegram_id: int, title: str, body: str, *, limit: int = 5,
    ) -> tuple[KnowledgeItem, ...]:
        """Return a small owner-scoped FTS candidate set for on-demand comparison."""
        if not 1 <= limit <= 5:
            raise ValueError("related knowledge limit is out of bounds")
        query = f"{title[:180]} {body[:119]}"
        matches = self.search_knowledge(telegram_id, query, limit=30)
        return tuple(item for item in matches if item.id != item_id)[:limit]

    def get_latest_verification(self, item_id: str, telegram_id: int):
        return self._get_verification(item_id, telegram_id, current_only=False)

    def get_current_verification(self, item_id: str, telegram_id: int, *, ttl_sec: int = 30 * 86400):
        return self._get_verification(item_id, telegram_id, current_only=True, ttl_sec=ttl_sec)

    def _get_verification(self, item_id: str, telegram_id: int, *, current_only: bool, ttl_sec: int = 30 * 86400):
        from ai_knowledge_bot.verification import (
            StoredVerification,
            content_fingerprint,
            verification_is_fresh,
        )

        item = self.get_knowledge(item_id, telegram_id)
        if item is None:
            return None
        fingerprint = content_fingerprint(item)
        revision_filter = " AND v.content_fingerprint=?" if current_only else ""
        params: tuple[object, ...] = (item_id, telegram_id, fingerprint) if current_only else (item_id, telegram_id)
        with self.db._lock:
            row = self.db.connection.execute(
                f"""SELECT v.* FROM knowledge_verifications v JOIN knowledge_items k ON k.id=v.knowledge_item_id
                   JOIN users u ON u.id=k.user_id
                   WHERE k.id=? AND u.telegram_id=?{revision_filter}
                   ORDER BY v.checked_at DESC, v.id DESC LIMIT 1""",
                params,
            ).fetchone()
            if row is None:
                return None
            is_current = row["content_fingerprint"] == fingerprint
            if current_only and not is_current:
                return None
            return StoredVerification(
                row["id"], item_id, row["content_fingerprint"], row["product"], row["version"],
                row["status"], row["explanation"], tuple(json.loads(row["claims_json"])),
                tuple(json.loads(row["conflicts_json"])), tuple(json.loads(row["sources_json"])),
                bool(row["is_partial"]), row["checked_at"], is_current,
                verification_is_fresh(row["checked_at"], ttl_sec),
            )

    def save_verification(self, item_id: str, telegram_id: int, fingerprint: str, report) -> bool:
        """Save a validated report only if the owner's knowledge revision still matches."""
        from ai_knowledge_bot.verification import content_fingerprint, verification_now

        if not isinstance(fingerprint, str) or len(fingerprint) != 64:
            raise ValueError("invalid knowledge fingerprint")
        if report.status not in {"confirmed", "discrepancy", "outdated", "version_dependent", "unverified"}:
            raise ValueError("invalid verification status")
        with self.db._lock, self.db.connection:
            row = self.db.connection.execute(
                """SELECT k.*, c.name AS category_name FROM knowledge_items k
                   JOIN users u ON u.id=k.user_id JOIN knowledge_categories c ON c.slug=k.category_slug
                   WHERE k.id=? AND u.telegram_id=?""", (item_id, telegram_id),
            ).fetchone()
            if row is None or content_fingerprint(self._item(row)) != fingerprint:
                return False
            self.db.connection.execute(
                """INSERT INTO knowledge_verifications
                   (id, knowledge_item_id, content_fingerprint, product, version, status, explanation,
                    claims_json, conflicts_json, sources_json, is_partial, checked_at, method)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'codex_hosted_search')""",
                (str(uuid.uuid4()), item_id, fingerprint, report.product[:120], report.version[:120], report.status,
                 report.explanation[:3000], json.dumps(report.claims, ensure_ascii=False),
                 json.dumps(report.conflicts, ensure_ascii=False), json.dumps(report.sources, ensure_ascii=False),
                 int(report.partial), report.checked_at or verification_now()),
            )
            return True

    def update_knowledge(
        self, item_id: str, telegram_id: int, *, title: str | None = None,
        body: str | None = None, category: str | None = None, tags: Iterable[str] | None = None,
    ) -> bool:
        changes: dict[str, object] = {}
        if title is not None:
            title = title.strip()
            if not 1 <= len(title) <= 300:
                raise ValueError("title length is invalid")
            changes["title"] = title
        if body is not None:
            body = body.strip()
            if not 1 <= len(body) <= 3000:
                raise ValueError("body length is invalid")
            changes["body"] = body
        if category is not None:
            if not re.fullmatch(r"[a-z0-9-]{1,40}", category):
                raise ValueError("invalid category")
            if not self.db.connection.execute(
                "SELECT 1 FROM knowledge_categories WHERE slug=? AND active=1", (category,),
            ).fetchone():
                raise ValueError("unknown category")
            changes["category_slug"] = category
        if tags is not None:
            changes["tags_json"] = json.dumps(_normalize_tags(tags), ensure_ascii=False)
        if not changes:
            return False
        changes["updated_at"] = utc_now()
        assignments = ", ".join(f"{key}=?" for key in changes)
        params = [*changes.values(), item_id, telegram_id]
        with self.db._lock, self.db.connection:
            cursor = self.db.connection.execute(
                f"UPDATE knowledge_items SET {assignments} WHERE id=? AND user_id=(SELECT id FROM users WHERE telegram_id=?)",
                params,
            )
            return cursor.rowcount == 1

    def delete_knowledge(self, item_id: str, telegram_id: int) -> bool:
        with self.db._lock, self.db.connection:
            cursor = self.db.connection.execute(
                "DELETE FROM knowledge_items WHERE id=? AND user_id=(SELECT id FROM users WHERE telegram_id=?)",
                (item_id, telegram_id),
            )
            return cursor.rowcount == 1

    def save_generated_prompt(
        self, telegram_id: int, source: KnowledgeItem, title: str, body: str,
    ) -> str:
        """Persist a prompt only after an explicit user action, retaining its source metadata."""
        title = title.strip()
        body = body.strip()
        if not 1 <= len(title) <= 300 or not 1 <= len(body) <= 3000:
            raise ValueError("generated prompt is outside library text limits")
        if source.source_basis not in {"speech", "frame", "ocr", "combined"}:
            raise ValueError("invalid source basis")
        if source.confidence not in {"high", "medium", "low"}:
            raise ValueError("invalid confidence")
        identifier = str(uuid.uuid4())
        now = utc_now()
        timestamp = source.video_start_sec
        if source.needs_verification or source.confidence == "low":
            timestamp = None
        with self.db._lock, self.db.connection:
            user = self.db.connection.execute(
                "SELECT id FROM users WHERE telegram_id=?", (telegram_id,),
            ).fetchone()
            category = self.db.connection.execute(
                "SELECT slug FROM knowledge_categories WHERE slug=? AND active=1", (source.category,),
            ).fetchone()
            if user is None or category is None:
                raise LookupError("owner or source category not found")
            self.db.connection.execute(
                """INSERT INTO knowledge_items
                   (id, user_id, title, kind, body, category_slug, youtube_id, video_title,
                    source_url, video_start_sec, source_basis, confidence, needs_verification,
                    created_at, updated_at)
                   VALUES (?, ?, ?, 'prompt', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (identifier, user["id"], title, body, source.category, source.video_id,
                 source.video_title[:300], source.video_url[:2048], timestamp, source.source_basis,
                 source.confidence, int(source.needs_verification), now, now),
            )
        return identifier

    @staticmethod
    def _validate_candidate(candidate: KnowledgeCandidate) -> None:
        if candidate.kind not in _KIND_MAP or candidate.source_basis not in _SOURCE_MAP:
            raise ValueError("invalid candidate type or source basis")
        if candidate.confidence not in {"high", "medium", "low"}:
            raise ValueError("invalid confidence")
        if type(candidate.needs_verification) is not bool:
            raise ValueError("invalid verification flag")
        if candidate.video_start_sec is not None and (type(candidate.video_start_sec) is not int or candidate.video_start_sec < 0):
            raise ValueError("invalid timestamp")
        if not candidate.title.strip() or len(candidate.title) > 300 or not candidate.body.strip() or len(candidate.body) > 1500:
            raise ValueError("candidate text length is invalid")

    @classmethod
    def _validate_payload(cls, item: dict) -> None:
        if item.get("kind") not in _KIND_MAP or item.get("source_basis") not in _SOURCE_MAP:
            raise ValueError("invalid candidate type or source basis")
        if item.get("confidence") not in {"high", "medium", "low"} or type(item.get("needs_verification")) is not bool:
            raise ValueError("invalid candidate confidence")
        if not isinstance(item.get("title"), str) or not item["title"].strip() or len(item["title"]) > 300:
            raise ValueError("invalid candidate title")
        if not isinstance(item.get("body"), str) or not item["body"].strip() or len(item["body"]) > 3000:
            raise ValueError("invalid candidate body")

    @staticmethod
    def _candidate_from_payload(item: dict, row, saved: bool) -> TemporaryCandidate:
        return TemporaryCandidate(
            item["candidate_id"], item["title"], item["kind"], item["body"], row["youtube_id"],
            row["video_title"], row["video_url"], item["video_start_sec"], item["source_basis"],
            item["confidence"], item["needs_verification"], saved,
        )

    @staticmethod
    def _item(row) -> KnowledgeItem:
        return KnowledgeItem(
            row["id"], row["title"], row["kind"], row["body"], row["category_slug"],
            tuple(json.loads(row["tags_json"])), row["youtube_id"], row["video_title"], row["source_url"],
            row["video_start_sec"], row["video_end_sec"], row["source_basis"], row["confidence"],
            bool(row["needs_verification"]), row["created_at"], row["updated_at"], bool(row["favourite"]),
        )


def _normalize_tags(tags: Iterable[str]) -> tuple[str, ...]:
    normalized = tuple(dict.fromkeys(tag.strip() for tag in tags if isinstance(tag, str) and tag.strip()))
    if len(normalized) > _MAX_TAGS or any(len(tag) > _MAX_TAG_LENGTH for tag in normalized):
        raise ValueError("tags exceed allowed limits")
    return normalized

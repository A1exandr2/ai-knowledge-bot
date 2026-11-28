CREATE TABLE knowledge_verifications (
    id TEXT PRIMARY KEY CHECK(length(id) = 36),
    knowledge_item_id TEXT NOT NULL REFERENCES knowledge_items(id) ON DELETE CASCADE,
    content_fingerprint TEXT NOT NULL CHECK(length(content_fingerprint) = 64),
    product TEXT NOT NULL CHECK(length(product) BETWEEN 1 AND 120),
    version TEXT NOT NULL DEFAULT '' CHECK(length(version) <= 120),
    status TEXT NOT NULL CHECK(status IN (
        'confirmed', 'discrepancy', 'outdated', 'version_dependent', 'unverified'
    )),
    explanation TEXT NOT NULL CHECK(length(explanation) BETWEEN 1 AND 3000),
    claims_json TEXT NOT NULL CHECK(length(claims_json) <= 12000 AND json_valid(claims_json)),
    conflicts_json TEXT NOT NULL CHECK(length(conflicts_json) <= 6000 AND json_valid(conflicts_json)),
    sources_json TEXT NOT NULL CHECK(length(sources_json) <= 12000 AND json_valid(sources_json)),
    is_partial INTEGER NOT NULL CHECK(is_partial IN (0, 1)),
    checked_at TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT 'codex_hosted_search'
        CHECK(method = 'codex_hosted_search')
);

CREATE INDEX knowledge_verifications_item_revision_idx
    ON knowledge_verifications(knowledge_item_id, content_fingerprint, checked_at DESC);

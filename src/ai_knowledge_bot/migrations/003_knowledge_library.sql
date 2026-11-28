CREATE TABLE knowledge_categories (
    slug TEXT PRIMARY KEY CHECK(length(slug) BETWEEN 1 AND 40),
    name TEXT NOT NULL UNIQUE CHECK(length(name) BETWEEN 1 AND 80),
    sort_order INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1))
);

INSERT INTO knowledge_categories(slug, name, sort_order) VALUES
    ('ai-llm', 'AI / LLM', 10),
    ('codex-skills', 'Codex / Skills', 20),
    ('devops', 'DevOps', 30),
    ('linux', 'Linux', 40),
    ('docker-kubernetes', 'Docker / Kubernetes', 50),
    ('ci-cd', 'CI/CD', 60),
    ('python-development', 'Python / Разработка', 70),
    ('security', 'Безопасность', 80),
    ('automation', 'Автоматизация', 90),
    ('other', 'Другое', 100);

CREATE TABLE temporary_analyses (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    youtube_id TEXT NOT NULL CHECK(length(youtube_id) = 11),
    video_title TEXT NOT NULL CHECK(length(video_title) <= 300),
    video_url TEXT NOT NULL CHECK(length(video_url) <= 2048),
    findings_json TEXT NOT NULL CHECK(length(findings_json) <= 65536 AND json_valid(findings_json)),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX temporary_analyses_expiry_idx ON temporary_analyses(expires_at);
CREATE INDEX temporary_analyses_owner_expiry_idx ON temporary_analyses(user_id, expires_at);

CREATE TABLE knowledge_items (
    id TEXT PRIMARY KEY CHECK(length(id) = 36),
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 300),
    kind TEXT NOT NULL CHECK(kind IN ('command', 'instruction', 'prompt', 'tool', 'tip', 'skill_idea')),
    body TEXT NOT NULL CHECK(length(body) BETWEEN 1 AND 3000),
    category_slug TEXT NOT NULL REFERENCES knowledge_categories(slug),
    tags_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(tags_json) AND json_type(tags_json) = 'array'),
    youtube_id TEXT NOT NULL CHECK(length(youtube_id) = 11),
    video_title TEXT NOT NULL CHECK(length(video_title) <= 300),
    source_url TEXT NOT NULL CHECK(length(source_url) <= 2048),
    video_start_sec INTEGER CHECK(video_start_sec IS NULL OR video_start_sec >= 0),
    video_end_sec INTEGER CHECK(video_end_sec IS NULL OR video_end_sec >= video_start_sec),
    source_basis TEXT NOT NULL CHECK(source_basis IN ('speech', 'frame', 'ocr', 'combined')),
    confidence TEXT NOT NULL CHECK(confidence IN ('high', 'medium', 'low')),
    needs_verification INTEGER NOT NULL CHECK(needs_verification IN (0, 1)),
    source_candidate_id TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata_json) AND json_type(metadata_json) = 'object'),
    favourite INTEGER NOT NULL DEFAULT 0 CHECK(favourite IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX knowledge_owner_created_idx ON knowledge_items(user_id, created_at DESC, id);
CREATE INDEX knowledge_owner_category_idx ON knowledge_items(user_id, category_slug, created_at DESC, id);
CREATE INDEX knowledge_source_idx ON knowledge_items(user_id, youtube_id, video_start_sec);
CREATE UNIQUE INDEX knowledge_source_candidate_idx ON knowledge_items(user_id, source_candidate_id)
    WHERE source_candidate_id IS NOT NULL;

CREATE VIRTUAL TABLE knowledge_fts USING fts5(
    item_id UNINDEXED,
    user_id UNINDEXED,
    title,
    body,
    tags,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER knowledge_items_ai AFTER INSERT ON knowledge_items BEGIN
    INSERT INTO knowledge_fts(item_id, user_id, title, body, tags)
    VALUES (new.id, new.user_id, new.title, new.body, new.tags_json);
END;

CREATE TRIGGER knowledge_items_au AFTER UPDATE ON knowledge_items BEGIN
    DELETE FROM knowledge_fts WHERE item_id = old.id;
    INSERT INTO knowledge_fts(item_id, user_id, title, body, tags)
    VALUES (new.id, new.user_id, new.title, new.body, new.tags_json);
END;

CREATE TRIGGER knowledge_items_ad AFTER DELETE ON knowledge_items BEGIN
    DELETE FROM knowledge_fts WHERE item_id = old.id;
END;

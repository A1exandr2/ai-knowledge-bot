ALTER TABLE chat_sessions ADD COLUMN rag_mode TEXT NOT NULL DEFAULT 'auto'
    CHECK(rag_mode IN ('auto', 'library'));

CREATE TABLE chat_message_web_sources (
    id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL REFERENCES chat_messages(id) ON DELETE CASCADE,
    title_snapshot TEXT NOT NULL CHECK(length(title_snapshot) BETWEEN 1 AND 300),
    source_url_snapshot TEXT NOT NULL CHECK(length(source_url_snapshot) BETWEEN 1 AND 2048),
    excerpt_snapshot TEXT NOT NULL DEFAULT '' CHECK(length(excerpt_snapshot) <= 1800),
    publisher_type TEXT NOT NULL DEFAULT 'third_party' CHECK(publisher_type IN ('official', 'third_party')),
    UNIQUE(message_id, source_url_snapshot)
);
CREATE INDEX chat_message_web_sources_message_idx
    ON chat_message_web_sources(message_id, id);

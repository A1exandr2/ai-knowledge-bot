CREATE TABLE IF NOT EXISTS chat_sessions (
    id TEXT PRIMARY KEY CHECK(length(id) = 36),
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    telegram_chat_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL CHECK(thread_id > 0),
    title TEXT NOT NULL CHECK(length(trim(title)) BETWEEN 1 AND 128),
    answer_mode TEXT NOT NULL DEFAULT 'library' CHECK(answer_mode IN ('library', 'general')),
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'closed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, thread_id)
);

CREATE INDEX IF NOT EXISTS chat_sessions_owner_updated_idx
    ON chat_sessions(user_id, updated_at DESC, id);
CREATE UNIQUE INDEX IF NOT EXISTS chat_sessions_telegram_thread_idx
    ON chat_sessions(telegram_chat_id, thread_id);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
    content TEXT NOT NULL CHECK(length(content) BETWEEN 1 AND 20000),
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS chat_messages_session_order_idx
    ON chat_messages(session_id, id);

CREATE TABLE IF NOT EXISTS chat_message_sources (
    id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL REFERENCES chat_messages(id) ON DELETE CASCADE,
    knowledge_item_id TEXT REFERENCES knowledge_items(id) ON DELETE SET NULL,
    title_snapshot TEXT NOT NULL CHECK(length(title_snapshot) BETWEEN 1 AND 300),
    source_url_snapshot TEXT NOT NULL CHECK(length(source_url_snapshot) BETWEEN 1 AND 2048),
    video_start_sec_snapshot INTEGER CHECK(video_start_sec_snapshot IS NULL OR video_start_sec_snapshot >= 0),
    UNIQUE(message_id, knowledge_item_id, title_snapshot)
);

CREATE INDEX IF NOT EXISTS chat_message_sources_message_idx
    ON chat_message_sources(message_id, id);

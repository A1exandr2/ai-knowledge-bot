ALTER TABLE chat_sessions ADD COLUMN conversation_summary TEXT NOT NULL DEFAULT ''
    CHECK(length(conversation_summary) <= 1200);
ALTER TABLE chat_sessions ADD COLUMN summary_through_message_id INTEGER NOT NULL DEFAULT 0
    CHECK(summary_through_message_id >= 0);

-- Telegram may retry delivery of an update. Keep its user message idempotent
-- without creating a parallel history or changing existing message rows.
ALTER TABLE chat_messages ADD COLUMN telegram_message_id INTEGER;

CREATE UNIQUE INDEX chat_messages_telegram_update_idx
    ON chat_messages(session_id, telegram_message_id)
    WHERE telegram_message_id IS NOT NULL;

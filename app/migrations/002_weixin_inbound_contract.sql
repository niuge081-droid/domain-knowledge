ALTER TABLE jobs
    ADD COLUMN account_id TEXT NOT NULL DEFAULT '';

ALTER TABLE jobs
    ADD COLUMN sender_id TEXT NOT NULL DEFAULT '';

ALTER TABLE jobs
    ADD COLUMN chat_type TEXT NOT NULL DEFAULT 'unknown'
    CHECK (chat_type IN ('direct', 'group', 'unknown'));

ALTER TABLE jobs
    ADD COLUMN identity_quality TEXT NOT NULL DEFAULT 'local'
    CHECK (identity_quality IN ('native', 'fallback', 'local'));

CREATE INDEX idx_jobs_weixin_identity
    ON jobs(channel_id, account_id, message_id);

CREATE INDEX idx_jobs_conversation
    ON jobs(channel_id, account_id, conversation_id, created_at);

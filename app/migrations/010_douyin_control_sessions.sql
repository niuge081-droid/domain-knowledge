CREATE TABLE douyin_control_sessions (
    account_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('active', 'inactive')
    ),
    activated_at TEXT NOT NULL,
    last_active_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (
        account_id,
        sender_id,
        conversation_id
    )
);

CREATE INDEX idx_douyin_control_sessions_expiry
    ON douyin_control_sessions(status, expires_at);

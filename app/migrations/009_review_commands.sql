CREATE TABLE review_commands (
    command_id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL CHECK (
        action IN ('approve', 'reject', 'resend')
    ),
    account_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL REFERENCES review_deliveries(delivery_id),
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    review_id TEXT NOT NULL REFERENCES review_requests(review_id),
    candidate_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('processing', 'completed', 'failed')
    ),
    response_json TEXT,
    error_summary TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE INDEX idx_review_commands_route
    ON review_commands(
        account_id,
        sender_id,
        conversation_id,
        created_at
    );

CREATE INDEX idx_review_commands_delivery
    ON review_commands(delivery_id, status, created_at);

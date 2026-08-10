CREATE TABLE daily_job_sequences (
    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
    account_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    local_date TEXT NOT NULL,
    daily_sequence INTEGER NOT NULL CHECK (daily_sequence >= 1),
    created_at TEXT NOT NULL,
    UNIQUE (
        account_id,
        sender_id,
        conversation_id,
        local_date,
        daily_sequence
    )
);

CREATE INDEX idx_daily_job_sequences_lookup
    ON daily_job_sequences(
        account_id,
        sender_id,
        conversation_id,
        local_date,
        daily_sequence
    );

INSERT INTO daily_job_sequences(
    job_id,
    account_id,
    sender_id,
    conversation_id,
    local_date,
    daily_sequence,
    created_at
)
SELECT
    job_id,
    account_id,
    sender_id,
    conversation_id,
    date(created_at, '+8 hours'),
    ROW_NUMBER() OVER (
        PARTITION BY
            account_id,
            sender_id,
            conversation_id,
            date(created_at, '+8 hours')
        ORDER BY created_at, job_id
    ),
    created_at
FROM jobs;

CREATE TABLE job_runtime_heartbeats (
    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
    claim_epoch INTEGER NOT NULL CHECK (claim_epoch >= 1),
    worker_id TEXT NOT NULL,
    worker_pid INTEGER,
    child_pid INTEGER,
    process_group_id INTEGER,
    process_started_at TEXT,
    current_stage TEXT NOT NULL,
    stage_started_at TEXT NOT NULL,
    last_heartbeat_at TEXT NOT NULL,
    stage_deadline_at TEXT NOT NULL,
    recovery_state TEXT NOT NULL DEFAULT 'active' CHECK (
        recovery_state IN (
            'active',
            'timeout_pending',
            'recovering',
            'closed'
        )
    ),
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_job_runtime_heartbeats_deadline
    ON job_runtime_heartbeats(
        recovery_state,
        stage_deadline_at,
        last_heartbeat_at
    );

CREATE TABLE notification_incidents (
    incident_id TEXT PRIMARY KEY,
    job_id TEXT REFERENCES jobs(job_id),
    stage TEXT NOT NULL,
    error_fingerprint TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (
        severity IN ('warning', 'error', 'critical')
    ),
    status TEXT NOT NULL CHECK (
        status IN ('open', 'recovered', 'final')
    ),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    recovered_at TEXT
);

CREATE UNIQUE INDEX idx_notification_incidents_open
    ON notification_incidents(job_id, stage, error_fingerprint)
    WHERE status = 'open';

CREATE INDEX idx_notification_incidents_job
    ON notification_incidents(job_id, status, last_seen_at);

CREATE TABLE notification_outbox (
    notification_id TEXT PRIMARY KEY,
    job_id TEXT REFERENCES jobs(job_id),
    incident_id TEXT REFERENCES notification_incidents(incident_id),
    notification_kind TEXT NOT NULL CHECK (
        notification_kind IN ('text', 'review_pdf')
    ),
    event_kind TEXT NOT NULL,
    account_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    dedupe_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN (
            'pending',
            'leased',
            'accepted_by_provider',
            'retry_wait',
            'delivery_uncertain',
            'final_failed',
            'cancelled'
        )
    ),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_attempt_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    provider_message_id TEXT,
    last_error_code TEXT,
    last_error_summary TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    accepted_at TEXT
);

CREATE INDEX idx_notification_outbox_delivery
    ON notification_outbox(status, next_attempt_at, created_at);

CREATE INDEX idx_notification_outbox_job
    ON notification_outbox(job_id, created_at);

CREATE INDEX idx_notification_outbox_conversation
    ON notification_outbox(conversation_id, created_at);

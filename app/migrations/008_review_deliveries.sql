CREATE TABLE review_deliveries (
    delivery_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    review_id TEXT NOT NULL REFERENCES review_requests(review_id),
    source_id TEXT NOT NULL,
    candidate_sha256 TEXT NOT NULL,
    renderer_version TEXT NOT NULL,
    pdf_sha256 TEXT,
    markdown_relative_path TEXT NOT NULL,
    pdf_relative_path TEXT NOT NULL,
    filename TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN (
            'planned',
            'rendered',
            'queued',
            'accepted_by_provider',
            'delivery_uncertain',
            'failed',
            'superseded'
        )
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(candidate_sha256, renderer_version)
);

CREATE INDEX idx_review_deliveries_job
    ON review_deliveries(job_id, status, created_at);

CREATE INDEX idx_review_deliveries_review
    ON review_deliveries(review_id, status, created_at);

ALTER TABLE notification_outbox
    ADD COLUMN review_delivery_id TEXT
    REFERENCES review_deliveries(delivery_id);

CREATE INDEX idx_notification_outbox_review_delivery
    ON notification_outbox(review_delivery_id, status, created_at);

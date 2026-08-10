CREATE TABLE production_candidate_metrics (
    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
    source_id TEXT NOT NULL,
    video_duration REAL,
    content_mode TEXT NOT NULL DEFAULT 'unknown',
    input_chars INTEGER,
    evidence_view_chars INTEGER,
    analyzer_status TEXT NOT NULL DEFAULT 'pending',
    personal_note_status TEXT NOT NULL DEFAULT 'pending',
    human_review_result TEXT NOT NULL DEFAULT 'not_requested',
    vault_projection_result TEXT NOT NULL DEFAULT 'not_requested',
    last_error_stage TEXT,
    last_error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (video_duration IS NULL OR video_duration >= 0),
    CHECK (input_chars IS NULL OR input_chars >= 0),
    CHECK (evidence_view_chars IS NULL OR evidence_view_chars >= 0)
);

CREATE INDEX idx_production_candidate_metrics_created
    ON production_candidate_metrics(created_at, job_id);

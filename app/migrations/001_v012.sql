PRAGMA foreign_keys = ON;

CREATE TABLE vault_profiles (
    profile_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK (
        mode IN ('default_write', 'promotion_only', 'read_only')
    ),
    root_path TEXT NOT NULL,
    projection_policy TEXT NOT NULL CHECK (
        projection_policy IN (
            'approved_source_only',
            'promotion_only',
            'read_only'
        )
    ),
    config_hash TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE jobs (
    job_id TEXT PRIMARY KEY,
    ingest_key TEXT NOT NULL UNIQUE,
    source_fingerprint TEXT NOT NULL,
    share_text TEXT NOT NULL,
    source_url TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    source_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    message_id TEXT NOT NULL,

    processing_status TEXT NOT NULL DEFAULT 'queued' CHECK (
        processing_status IN (
            'queued',
            'processing',
            'retry_wait',
            'completed',
            'failed',
            'blocked_config'
        )
    ),
    current_stage TEXT NOT NULL DEFAULT 'accepted',
    acquisition_status TEXT NOT NULL DEFAULT 'not_started' CHECK (
        acquisition_status IN (
            'not_started',
            'resolving',
            'downloading',
            'downloaded',
            'link_only',
            'unavailable',
            'failed'
        )
    ),
    media_status TEXT NOT NULL DEFAULT 'not_started' CHECK (
        media_status IN (
            'not_started',
            'available',
            'invalid',
            'not_required',
            'failed'
        )
    ),
    transcript_status TEXT NOT NULL DEFAULT 'not_run' CHECK (
        transcript_status IN (
            'not_run',
            'usable',
            'short_but_usable',
            'low_confidence',
            'hallucination_suspected',
            'no_speech',
            'failed'
        )
    ),
    visual_status TEXT NOT NULL DEFAULT 'not_run' CHECK (
        visual_status IN (
            'not_run',
            'usable',
            'low_confidence',
            'no_text',
            'insufficient_frames',
            'failed'
        )
    ),
    content_mode TEXT NOT NULL DEFAULT 'unknown' CHECK (
        content_mode IN (
            'audio_primary',
            'visual_primary',
            'mixed',
            'low_information',
            'unknown'
        )
    ),
    content_class TEXT NOT NULL DEFAULT 'uncertain' CHECK (
        content_class IN (
            'knowledge',
            'opinion',
            'news',
            'advertisement',
            'entertainment',
            'personal_life',
            'uncertain'
        )
    ),
    analysis_status TEXT NOT NULL DEFAULT 'not_started' CHECK (
        analysis_status IN (
            'not_started',
            'ready',
            'analyzing',
            'draft',
            'needs_evidence',
            'blocked_quality',
            'failed'
        )
    ),
    review_status TEXT NOT NULL DEFAULT 'not_requested' CHECK (
        review_status IN (
            'not_requested',
            'pending',
            'approved',
            'rejected',
            'needs_revision',
            'expired'
        )
    ),
    projection_status TEXT NOT NULL DEFAULT 'not_requested' CHECK (
        projection_status IN (
            'not_requested',
            'eligible',
            'planned',
            'file_written',
            'committed',
            'conflict',
            'blocked',
            'failed'
        )
    ),

    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1),
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,

    target_profile_id TEXT NOT NULL REFERENCES vault_profiles(profile_id),
    target_root_snapshot TEXT NOT NULL,
    target_config_hash TEXT NOT NULL,
    target_mode TEXT NOT NULL CHECK (
        target_mode IN ('default_write', 'promotion_only', 'read_only')
    ),
    target_projection_policy TEXT NOT NULL CHECK (
        target_projection_policy IN (
            'approved_source_only',
            'promotion_only',
            'read_only'
        )
    ),
    target_frozen_at TEXT NOT NULL,

    runtime_item_relative_path TEXT,
    current_artifact_hash TEXT,
    draft_sha256 TEXT,
    evidence_manifest_hash TEXT,
    analyzer_version TEXT,
    prompt_version TEXT,
    schema_version TEXT,

    last_error_kind TEXT,
    last_error_stage TEXT,
    last_error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_jobs_queue
    ON jobs(processing_status, available_at, created_at, job_id);

CREATE INDEX idx_jobs_source
    ON jobs(source_fingerprint, created_at);

CREATE INDEX idx_jobs_message
    ON jobs(channel_id, conversation_id, message_id);

CREATE TABLE job_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    event_type TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX idx_job_events_job
    ON job_events(job_id, event_id);

CREATE TABLE review_requests (
    review_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    object_kind TEXT NOT NULL CHECK (
        object_kind IN ('source_note')
    ),
    object_id TEXT NOT NULL,
    draft_sha256 TEXT NOT NULL,
    evidence_manifest_hash TEXT NOT NULL,
    analyzer_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    target_profile_id TEXT NOT NULL REFERENCES vault_profiles(profile_id),
    target_root_snapshot TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN (
            'pending',
            'approved',
            'rejected',
            'needs_revision',
            'expired'
        )
    ),
    reviewer_id TEXT,
    decision_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE INDEX idx_reviews_pending
    ON review_requests(status, created_at);

CREATE INDEX idx_reviews_job
    ON review_requests(job_id, object_kind, object_id);

CREATE TABLE evidence_items (
    evidence_id TEXT PRIMARY KEY,
    evidence_ref TEXT NOT NULL UNIQUE,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    source_id TEXT NOT NULL,
    evidence_type TEXT NOT NULL CHECK (
        evidence_type IN (
            'metadata',
            'transcript',
            'visual_ocr',
            'audio_metric',
            'human_note'
        )
    ),
    start_ms INTEGER,
    end_ms INTEGER,
    frame_ref TEXT,
    excerpt TEXT,
    artifact_relative_path TEXT,
    artifact_sha256 TEXT,
    confidence REAL NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
    quality_warnings_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    CHECK (start_ms IS NULL OR start_ms >= 0),
    CHECK (end_ms IS NULL OR end_ms >= start_ms),
    CHECK (
        artifact_relative_path IS NULL
        OR (
            substr(artifact_relative_path, 1, 1) != '/'
            AND artifact_relative_path NOT LIKE '../%'
        )
    )
);

CREATE INDEX idx_evidence_job
    ON evidence_items(job_id, evidence_type);

CREATE TRIGGER evidence_items_immutable_update
BEFORE UPDATE ON evidence_items
BEGIN
    SELECT RAISE(ABORT, 'evidence_items are immutable');
END;

CREATE TRIGGER evidence_items_immutable_delete
BEFORE DELETE ON evidence_items
BEGIN
    SELECT RAISE(ABORT, 'evidence_items are immutable');
END;

CREATE TABLE publications (
    publication_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    review_id TEXT NOT NULL REFERENCES review_requests(review_id),
    projection_operation_id TEXT NOT NULL UNIQUE,
    target_profile_id TEXT NOT NULL REFERENCES vault_profiles(profile_id),
    target_root_snapshot TEXT NOT NULL,
    target_relative_path TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    UNIQUE(target_profile_id, target_root_snapshot, target_relative_path)
);

CREATE TABLE projection_operations (
    operation_id TEXT PRIMARY KEY,
    projection_key TEXT NOT NULL UNIQUE,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    review_id TEXT NOT NULL REFERENCES review_requests(review_id),
    target_profile_id TEXT NOT NULL REFERENCES vault_profiles(profile_id),
    target_root_snapshot TEXT NOT NULL,
    target_relative_path TEXT NOT NULL,
    draft_sha256 TEXT NOT NULL,
    expected_previous_sha256 TEXT,
    written_sha256 TEXT,
    status TEXT NOT NULL DEFAULT 'planned' CHECK (
        status IN (
            'planned',
            'file_written',
            'committed',
            'conflict',
            'failed'
        )
    ),
    temp_relative_path TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    committed_at TEXT
);

CREATE INDEX idx_projection_job
    ON projection_operations(job_id, created_at);

CREATE TABLE legacy_sources (
    legacy_id TEXT PRIMARY KEY,
    absolute_path TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL,
    read_only INTEGER NOT NULL DEFAULT 1 CHECK (read_only = 1),
    registered_at TEXT NOT NULL
);

CREATE TRIGGER legacy_sources_immutable_update
BEFORE UPDATE ON legacy_sources
BEGIN
    SELECT RAISE(ABORT, 'legacy_sources are immutable');
END;

CREATE TRIGGER legacy_sources_immutable_delete
BEFORE DELETE ON legacy_sources
BEGIN
    SELECT RAISE(ABORT, 'legacy_sources are immutable');
END;

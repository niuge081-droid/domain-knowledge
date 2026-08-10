CREATE TABLE knowledge_anchors (
    anchor_id TEXT PRIMARY KEY,
    canonical_name TEXT NOT NULL UNIQUE,
    normalized_name TEXT NOT NULL UNIQUE,
    file_name TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('promoted', 'merged', 'rejected')),
    description TEXT,
    promotion_reason TEXT,
    merged_into TEXT REFERENCES knowledge_anchors(anchor_id),
    source_count INTEGER NOT NULL DEFAULT 0 CHECK (source_count >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE knowledge_anchor_aliases (
    alias_id TEXT PRIMARY KEY,
    anchor_id TEXT NOT NULL REFERENCES knowledge_anchors(anchor_id),
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    UNIQUE(anchor_id, normalized_alias)
);

CREATE TABLE knowledge_anchor_candidates (
    candidate_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    raw_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    candidate_kind TEXT NOT NULL
        CHECK (candidate_kind IN ('knowledge', 'topic', 'entity')),
    status TEXT NOT NULL
        CHECK (status IN ('candidate', 'resolved', 'rejected')),
    resolved_anchor_id TEXT REFERENCES knowledge_anchors(anchor_id),
    possible_existing_anchor_id TEXT REFERENCES knowledge_anchors(anchor_id),
    confidence REAL,
    definition TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source_id, normalized_name)
);

CREATE INDEX idx_anchor_candidates_normalized_status
    ON knowledge_anchor_candidates(normalized_name, status);

CREATE TABLE knowledge_anchor_sources (
    anchor_id TEXT NOT NULL REFERENCES knowledge_anchors(anchor_id),
    source_id TEXT NOT NULL,
    candidate_id TEXT REFERENCES knowledge_anchor_candidates(candidate_id),
    created_at TEXT NOT NULL,
    PRIMARY KEY(anchor_id, source_id)
);

CREATE TABLE candidate_anchor_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    candidate_sha256 TEXT NOT NULL UNIQUE,
    anchor_ids_json TEXT NOT NULL,
    anchor_names_json TEXT NOT NULL,
    new_anchor_specs_json TEXT NOT NULL DEFAULT '[]',
    snapshot_sha256 TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TRIGGER candidate_anchor_snapshots_immutable_update
BEFORE UPDATE ON candidate_anchor_snapshots
BEGIN
    SELECT RAISE(ABORT, 'candidate_anchor_snapshots are immutable');
END;

CREATE TRIGGER candidate_anchor_snapshots_immutable_delete
BEFORE DELETE ON candidate_anchor_snapshots
BEGIN
    SELECT RAISE(ABORT, 'candidate_anchor_snapshots are immutable');
END;

CREATE TABLE anchor_projection_operations (
    operation_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    review_id TEXT NOT NULL REFERENCES review_requests(review_id),
    candidate_sha256 TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('planned', 'files_written', 'committed', 'failed')),
    created_paths_json TEXT NOT NULL DEFAULT '[]',
    reused_paths_json TEXT NOT NULL DEFAULT '[]',
    error_summary TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    committed_at TEXT,
    UNIQUE(job_id, candidate_sha256, snapshot_sha256)
);

CREATE INDEX idx_anchor_projection_status
    ON anchor_projection_operations(status, updated_at);

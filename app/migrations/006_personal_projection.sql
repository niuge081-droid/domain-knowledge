ALTER TABLE projection_operations
ADD COLUMN projection_kind TEXT NOT NULL DEFAULT 'audit_source_note'
CHECK (projection_kind IN ('audit_source_note', 'personal_source_note'));

ALTER TABLE projection_operations
ADD COLUMN candidate_sha256 TEXT;

CREATE INDEX idx_projection_kind_status
    ON projection_operations(projection_kind, status, created_at);

CREATE TABLE personal_candidate_approvals (
    review_id TEXT PRIMARY KEY REFERENCES review_requests(review_id),
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id),
    source_id TEXT NOT NULL,
    candidate_relative_path TEXT NOT NULL,
    candidate_sha256 TEXT NOT NULL,
    candidate_record_sha256 TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    bound_at TEXT NOT NULL,
    UNIQUE(job_id, candidate_sha256)
);

CREATE TRIGGER personal_candidate_approvals_immutable_update
BEFORE UPDATE ON personal_candidate_approvals
BEGIN
    SELECT RAISE(ABORT, 'personal_candidate_approvals are immutable');
END;

CREATE TRIGGER personal_candidate_approvals_immutable_delete
BEFORE DELETE ON personal_candidate_approvals
BEGIN
    SELECT RAISE(ABORT, 'personal_candidate_approvals are immutable');
END;

CREATE TRIGGER projection_operations_personal_binding_insert
BEFORE INSERT ON projection_operations
WHEN NEW.projection_kind = 'personal_source_note'
BEGIN
    SELECT CASE
        WHEN NEW.candidate_sha256 IS NULL THEN
            RAISE(ABORT, 'personal projection requires candidate_sha256')
        WHEN NOT EXISTS (
            SELECT 1
            FROM personal_candidate_approvals
            WHERE review_id = NEW.review_id
              AND job_id = NEW.job_id
              AND candidate_sha256 = NEW.candidate_sha256
        ) THEN
            RAISE(ABORT, 'personal projection approval binding mismatch')
    END;
END;

CREATE TRIGGER projection_operations_audit_candidate_insert
BEFORE INSERT ON projection_operations
WHEN NEW.projection_kind = 'audit_source_note'
     AND NEW.candidate_sha256 IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'audit projection cannot bind personal candidate');
END;

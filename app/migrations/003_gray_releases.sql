CREATE TABLE gray_releases (
    release_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'active' CHECK (
        status IN ('active', 'closed')
    ),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    max_unique_tasks INTEGER NOT NULL CHECK (
        max_unique_tasks BETWEEN 1 AND 3
    ),
    allow_vault_projection INTEGER NOT NULL DEFAULT 0 CHECK (
        allow_vault_projection IN (0, 1)
    ),
    allow_publication INTEGER NOT NULL DEFAULT 0 CHECK (
        allow_publication IN (0, 1)
    ),
    purpose TEXT NOT NULL,
    created_by TEXT NOT NULL,
    closed_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE gray_release_authorizations (
    release_id TEXT NOT NULL REFERENCES gray_releases(release_id),
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    authorization_type TEXT NOT NULL DEFAULT 'single_task' CHECK (
        authorization_type = 'single_task'
    ),
    status TEXT NOT NULL DEFAULT 'authorized' CHECK (
        status IN ('authorized', 'claimed', 'consumed', 'cancelled')
    ),
    retry_allowed INTEGER NOT NULL DEFAULT 1 CHECK (
        retry_allowed IN (0, 1)
    ),
    authorized_at TEXT NOT NULL,
    first_claimed_at TEXT,
    last_claimed_at TEXT,
    consumed_at TEXT,
    cancelled_at TEXT,
    claim_count INTEGER NOT NULL DEFAULT 0 CHECK (claim_count >= 0),
    PRIMARY KEY (release_id, job_id)
);

CREATE INDEX idx_gray_release_authorizations_job
    ON gray_release_authorizations(job_id, status);

CREATE INDEX idx_gray_release_authorizations_release
    ON gray_release_authorizations(release_id, status, job_id);

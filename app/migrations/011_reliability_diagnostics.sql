ALTER TABLE jobs
    ADD COLUMN download_error_type TEXT CHECK (
        download_error_type IS NULL OR download_error_type IN (
            'short_link_resolve_failed',
            'page_fetch_failed',
            'media_url_missing',
            'media_download_failed',
            'artifact_invalid'
        )
    );

ALTER TABLE notification_outbox
    ADD COLUMN manual_retry_of_notification_id TEXT
    REFERENCES notification_outbox(notification_id);

CREATE INDEX idx_jobs_download_error_type
    ON jobs(download_error_type);

CREATE INDEX idx_notification_outbox_manual_retry
    ON notification_outbox(manual_retry_of_notification_id);

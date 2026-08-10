CREATE TRIGGER production_candidate_metrics_review_update
AFTER UPDATE OF status ON review_requests
BEGIN
    UPDATE production_candidate_metrics
    SET human_review_result = NEW.status,
        updated_at = NEW.updated_at
    WHERE job_id = NEW.job_id;
END;

CREATE TRIGGER production_candidate_metrics_projection_update
AFTER UPDATE OF projection_status ON jobs
BEGIN
    UPDATE production_candidate_metrics
    SET vault_projection_result = NEW.projection_status,
        updated_at = NEW.updated_at
    WHERE job_id = NEW.job_id;
END;

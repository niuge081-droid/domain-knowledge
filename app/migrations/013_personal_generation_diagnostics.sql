ALTER TABLE production_candidate_metrics
    ADD COLUMN personal_generation_mode TEXT CHECK (
        personal_generation_mode IS NULL OR personal_generation_mode IN (
            'normal',
            'retry',
            'deterministic_fallback'
        )
    );

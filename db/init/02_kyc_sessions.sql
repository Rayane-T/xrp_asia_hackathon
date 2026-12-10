-- One row per identity check opened with the provider (Sumsub). No personal data: the provider
-- knows the household only as external_user_id, a random value, and this table keeps only the
-- verdict. Runs after 01_schema.sql on a new database. On a database that already exists, run
--   python scripts/upgrade_db.py
-- which applies this same file (it is safe to run twice).
CREATE TABLE IF NOT EXISTS kyc_sessions (
    id                SERIAL PRIMARY KEY,
    household_id      INTEGER NOT NULL REFERENCES households(id),
    external_user_id  TEXT NOT NULL UNIQUE,
    applicant_id      TEXT,                        -- the provider's own id for this check
    state             TEXT NOT NULL DEFAULT 'started'
                      CHECK (state IN ('started','pending','approved','rejected')),
    detail            TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS kyc_sessions_household ON kyc_sessions(household_id);

-- Need scores: the paragraph that describes each household, and the committee's discussions.
-- Runs after 01_schema.sql on a new database. On a database that already exists, run
--   python scripts/upgrade_db.py
-- which applies this same file (it is safe to run twice).
ALTER TABLE households ADD COLUMN IF NOT EXISTS situation TEXT NOT NULL DEFAULT '';  -- personal data: never on the ledger
ALTER TABLE households ADD COLUMN IF NOT EXISTS need_score NUMERIC(5,1) CHECK (need_score BETWEEN 0 AND 100);
ALTER TABLE households ADD COLUMN IF NOT EXISTS need_assessment INTEGER;             -- the discussion that set it
ALTER TABLE households DROP COLUMN IF EXISTS category;                               -- replaced by the paragraph

CREATE TABLE IF NOT EXISTS need_assessments (
    id               SERIAL PRIMARY KEY,
    household_id     INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    case_digest      TEXT NOT NULL,              -- sha256 of what the committee read (paragraph, variables, band)
    baseline         NUMERIC(5,1) NOT NULL,      -- from the rules
    low              NUMERIC(5,1) NOT NULL,      -- the band the committee could settle in
    high             NUMERIC(5,1) NOT NULL,
    score            NUMERIC(5,1) NOT NULL CHECK (score BETWEEN low AND high),
    voice            TEXT NOT NULL,              -- 'scripted', or the model's name
    transcript       JSONB NOT NULL,             -- the whole discussion; it quotes the paragraph, so it stays here
    transcript_hash  TEXT NOT NULL,              -- this is what goes on the ledger
    rules_hash       TEXT NOT NULL,
    anchor_hash      TEXT,                       -- the ledger transaction that carries the hash
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS need_assessments_household ON need_assessments(household_id);

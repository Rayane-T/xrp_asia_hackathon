-- Need scores: the paragraph that describes each household, the conditions recorded for it, and
-- the agents' checks of one against the other.
-- Runs after 01_schema.sql on a new database. On a database that already exists, run
--   python scripts/upgrade_db.py
-- which applies this same file (it is safe to run twice).
ALTER TABLE households ADD COLUMN IF NOT EXISTS situation TEXT NOT NULL DEFAULT '';  -- personal data: never on the ledger
ALTER TABLE households ADD COLUMN IF NOT EXISTS conditions TEXT[] NOT NULL DEFAULT '{}';  -- codes from rules.yaml; the score is computed from these
ALTER TABLE households ADD COLUMN IF NOT EXISTS need_check INTEGER;                  -- the latest check of the record
ALTER TABLE households DROP COLUMN IF EXISTS category;                               -- replaced by the conditions
-- A first version let a committee of agents settle the score. The score now follows from the
-- recorded conditions alone, and what that committee stored is dropped.
ALTER TABLE households DROP COLUMN IF EXISTS need_score;
ALTER TABLE households DROP COLUMN IF EXISTS need_assessment;
DROP TABLE IF EXISTS need_assessments;

CREATE TABLE IF NOT EXISTS need_checks (
    id               SERIAL PRIMARY KEY,
    household_id     INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    case_digest      TEXT NOT NULL,              -- sha256 of what the agents read (paragraph, record, list of conditions)
    consistent       BOOLEAN NOT NULL,           -- the paragraph supports every recorded condition and shows no other
    findings         JSONB NOT NULL,             -- one entry per condition recorded or shown: supported, unsupported, unrecorded
    voice            TEXT NOT NULL,              -- 'scripted', or the model's name
    transcript       JSONB NOT NULL,             -- the whole check; it quotes the paragraph, so it stays here
    transcript_hash  TEXT NOT NULL,              -- this is what goes on the ledger
    rules_hash       TEXT NOT NULL,
    anchor_hash      TEXT,                       -- the ledger transaction that carries the hash
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS need_checks_household ON need_checks(household_id);

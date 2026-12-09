-- Ground reports written by accredited field agents, and what the scorer made of each.
-- Runs after 01_schema.sql on a new database. On a database that already exists, run
--   python scripts/upgrade_db.py
-- which applies this same file (it is safe to run twice).
CREATE TABLE IF NOT EXISTS field_reports (
    id            SERIAL PRIMARY KEY,
    disaster_id   TEXT NOT NULL REFERENCES disasters(id),
    zone_code     TEXT NOT NULL REFERENCES zones(zone_code),
    reporter      TEXT NOT NULL,                 -- the accredited agent's name in rules.yaml
    body          TEXT NOT NULL,                 -- the report as written
    body_hash     TEXT NOT NULL,                 -- sha256 of the text; this is what the agent signs
    sent_at       BIGINT NOT NULL,               -- Unix seconds, part of the signed message
    public_key    TEXT NOT NULL,
    signature     TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT 'received'
                  CHECK (state IN ('received','scored','unusable','failed')),
    score         NUMERIC(5,1) CHECK (score BETWEEN 0 AND 100),
    scorer        TEXT,                          -- the model id, or 'keywords'
    answer        JSONB,                         -- the scorer's whole answer, kept for the audit
    review_block  INTEGER,                       -- the review this report was first counted in
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (disaster_id, reporter, body_hash, sent_at)
);
CREATE INDEX IF NOT EXISTS field_reports_disaster ON field_reports(disaster_id);

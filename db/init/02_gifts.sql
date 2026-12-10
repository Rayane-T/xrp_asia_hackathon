-- Gifts from private people to the community layer of the pool. A cache of the ledger: each row
-- is one validated Payment to the community account and can be rebuilt from that account's
-- transactions. No personal data: the name is the one the giver chose to write in the public memo.
-- Runs after 01_schema.sql on a new database. On a database that already exists, run
--   python scripts/upgrade_db.py
-- which applies this same file (it is safe to run twice).
CREATE TABLE IF NOT EXISTS gifts (
    id              SERIAL PRIMARY KEY,
    tx_hash         TEXT NOT NULL UNIQUE,          -- the giver's Payment
    ledger_index    BIGINT NOT NULL,
    donor_address   TEXT NOT NULL,
    donor_name      TEXT NOT NULL DEFAULT '',
    amount          NUMERIC(18,2) NOT NULL CHECK (amount > 0),
    disaster_id     TEXT REFERENCES disasters(id), -- NULL: an open gift, shared at the next disaster
    zone_code       TEXT REFERENCES zones(zone_code),
    note            TEXT NOT NULL DEFAULT '',
    deposit_hash    TEXT,                          -- VaultDeposit that put it in the pool
    state           TEXT NOT NULL DEFAULT 'received'
                    CHECK (state IN ('received','pooled','distributing','distributed')),
    distributed     NUMERIC(18,2) NOT NULL DEFAULT 0,
    escrows         INTEGER NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

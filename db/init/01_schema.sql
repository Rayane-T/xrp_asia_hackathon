-- Registry of people and disaster zones, plus the cache of what is on the ledger.
-- Run once by the database owner when the Postgres volume is first created.
-- The ledger is the source of truth; every state here except the encrypted
-- preimages can be rebuilt from it.

CREATE TABLE zones (
    zone_code   TEXT PRIMARY KEY CHECK (zone_code ~ '^[A-Z]{2}-[0-9]{2}-[0-9]{3}$'),
    name        TEXT NOT NULL,
    prefecture  TEXT NOT NULL
);

CREATE TABLE households (
    id                SERIAL PRIMARY KEY,
    household_hash    TEXT NOT NULL UNIQUE,       -- salted; the only identifier that goes on-chain
    national_id_hash  TEXT NOT NULL,              -- salted hash; the raw id is never stored
    zone_code         TEXT NOT NULL REFERENCES zones(zone_code),
    address           TEXT NOT NULL,
    members           INTEGER NOT NULL CHECK (members >= 1),
    situation         TEXT NOT NULL DEFAULT '',   -- a paragraph on the household's situation; see 02_needs.sql
    wallet_address    TEXT,
    prior_disasters   INTEGER NOT NULL DEFAULT 0 CHECK (prior_disasters >= 0),
    delegate_id       TEXT,
    status            TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','hold','rejected')),
    status_reason     TEXT
);
CREATE INDEX households_zone ON households(zone_code);
CREATE INDEX households_nid ON households(national_id_hash);

CREATE TABLE disasters (
    id                TEXT PRIMARY KEY,
    hazard            TEXT NOT NULL CHECK (hazard IN ('typhoon','flood','heatwave','earthquake')),
    attestation_hash  TEXT,
    rules_hash        TEXT NOT NULL,
    simulated         BOOLEAN NOT NULL DEFAULT FALSE,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE zone_scores (
    disaster_id  TEXT NOT NULL REFERENCES disasters(id),
    zone_code    TEXT NOT NULL REFERENCES zones(zone_code),
    score        NUMERIC(5,2) NOT NULL CHECK (score BETWEEN 0 AND 100),
    tier         INTEGER NOT NULL CHECK (tier BETWEEN 0 AND 3),
    PRIMARY KEY (disaster_id, zone_code)
);

CREATE TABLE allocations (
    id               SERIAL PRIMARY KEY,
    disaster_id      TEXT NOT NULL REFERENCES disasters(id),
    household_id     INTEGER NOT NULL REFERENCES households(id),
    layer            TEXT NOT NULL,
    tranche          INTEGER NOT NULL DEFAULT 1,
    owner_address    TEXT NOT NULL,              -- donor layer account: owner of the escrow
    destination      TEXT NOT NULL,              -- survivor wallet
    amount           NUMERIC(18,2) NOT NULL CHECK (amount > 0),
    tier             INTEGER NOT NULL,
    condition        TEXT NOT NULL,
    preimage_enc     TEXT NOT NULL,              -- Fernet-encrypted; key is not in this database
    cancel_after     BIGINT NOT NULL,            -- Ripple epoch seconds
    escrow_sequence  BIGINT,
    state            TEXT NOT NULL DEFAULT 'pending'
                     CHECK (state IN ('pending','open','released','expired','failed','closed_externally')),
    failure_reason   TEXT,
    create_hash      TEXT,
    finish_hash      TEXT,
    cancel_hash      TEXT,
    redeposit_hash   TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (disaster_id, household_id, layer, tranche)
);
CREATE INDEX allocations_state ON allocations(state);

CREATE TABLE fraud_events (
    id            SERIAL PRIMARY KEY,
    household_id  INTEGER REFERENCES households(id),
    wallet        TEXT,
    stage         TEXT NOT NULL CHECK (stage IN ('precheck','posthoc')),
    rule          TEXT NOT NULL,
    score         INTEGER NOT NULL,
    outcome       TEXT NOT NULL CHECK (outcome IN ('pass','hold','reject','flag')),
    detail        TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE notifications (
    id          SERIAL PRIMARY KEY,
    audience    TEXT NOT NULL,                   -- household:<id> | donor:<layer> | coordinator
    kind        TEXT NOT NULL,
    body        TEXT NOT NULL,
    tx_hash     TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Public log of the oracle agents' protocol: who reported what, who accepted, who refused and why.
CREATE TABLE oracle_messages (
    disaster_id   TEXT NOT NULL,
    seq           INTEGER NOT NULL,
    performative  TEXT NOT NULL CHECK (performative IN ('INFORM','PROPOSE','ACCEPT','REJECT')),
    sender        TEXT NOT NULL,
    content       JSONB NOT NULL,
    signature     TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (disaster_id, seq)
);

-- Offline claims received through the mesh gateway. The unique nonce is the replay guard.
CREATE TABLE offline_claims (
    id               SERIAL PRIMARY KEY,
    household_id     INTEGER NOT NULL REFERENCES households(id),
    nonce            TEXT NOT NULL,
    ticket_sequence  BIGINT NOT NULL,
    accept_hash      TEXT,
    released         INTEGER,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (household_id, nonce)
);

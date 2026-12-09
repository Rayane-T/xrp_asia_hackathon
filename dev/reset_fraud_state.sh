#!/bin/sh
# Rehearsal helper: forget post-hoc fraud flags and give every household a fresh pre-check.
# Runs as the database owner, because the application role cannot delete audit rows.
set -eu
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -q <<'SQL'
DELETE FROM fraud_events;
UPDATE households SET status = 'active', status_reason = NULL;
SQL
echo "fraud state reset; the pre-check runs again at the next disaster"

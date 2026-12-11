"""Bring a database that already exists up to date, without touching its rows.

A new database gets its whole schema from db/init when its volume is first created. One that
was created before ground reports, the identity provider, need scores or private gifts existed lacks their
tables and columns; this script adds them (as the database owner, since the application's own
role may not create tables), gives the field agents their signing keys, and replaces each
household's old one-word category by the paragraph on its situation. Safe to run more than once.

    python scripts/upgrade_db.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import psycopg  # noqa: E402
from psycopg import sql  # noqa: E402

from app import registry  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.oracle import intake  # noqa: E402
from app.rules import engine as rules_engine  # noqa: E402
from app.secrets_store import KeyStore  # noqa: E402

ADDED = [ROOT / "db" / "init" / "02_field_reports.sql", ROOT / "db" / "init" / "02_kyc_sessions.sql",
         ROOT / "db" / "init" / "02_needs.sql", ROOT / "db" / "init" / "02_gifts.sql",
         ROOT / "db" / "init" / "02_hazards.sql"]
TABLES = ["field_reports", "kyc_sessions", "need_checks", "gifts"]


def main() -> int:
    settings = get_settings()  # also loads .env
    owner, password = os.environ.get("POSTGRES_USER"), os.environ.get("POSTGRES_PASSWORD")
    app_user = os.environ.get("APP_DB_USER")
    if not (owner and password and app_user):
        raise SystemExit("POSTGRES_USER, POSTGRES_PASSWORD and APP_DB_USER must be set in .env "
                         "(python scripts/init_env.py writes them).")
    url = (f"postgresql://{owner}:{password}@{os.environ.get('DB_HOST', '127.0.0.1')}:"
           f"{os.environ.get('DB_PORT', '5432')}/{os.environ.get('POSTGRES_DB', 'relief')}")
    try:
        conn = psycopg.connect(url)
    except psycopg.OperationalError as exc:
        raise SystemExit(f"The database is not reachable as its owner: {exc}\n"
                         "Start it with:  docker compose up -d db")
    registry.require_current()  # a database from before the typhoon scenario is recreated, not upgraded
    with conn:
        for path in ADDED:
            conn.execute(path.read_text())
            print(f"applied {path.relative_to(ROOT)}")
        for table in TABLES:
            conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(app_user)))
            conn.execute(sql.SQL("GRANT USAGE, SELECT ON SEQUENCE {} TO {}").format(
                sql.Identifier(f"{table}_id_seq"), sql.Identifier(app_user)))
        print(f"granted {', '.join(TABLES)} to {app_user}")
    made = intake.ensure_keys(KeyStore(), rules_engine.load_rules(settings.rules_path))
    print(f"field agents' keys: {', '.join(made) + ' created' if made else 'all present'}")
    filled = registry.seed()  # households seeded before situations existed get their paragraph
    print(f"registry: {filled} households, each with the paragraph on its situation")
    print("done. Check the need records:  python scripts/assess.py")
    print("then restart the app:  docker compose up -d --build app")
    return 0


if __name__ == "__main__":
    sys.exit(main())

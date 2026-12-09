"""Mock government registry: synthetic households and zones only.

The raw national id is hashed with a salt before it is stored and is never kept.
Only the salted household hash ever appears on the ledger.
"""
from __future__ import annotations

import hashlib
import hmac
import random
from typing import List

from app import db
from app.config import get_settings

ZONES = [
    ("JP-17-201", "Kanazawa", "JP-17"),
    ("JP-17-202", "Nanao", "JP-17"),
    ("JP-17-204", "Wajima", "JP-17"),
    ("JP-17-205", "Suzu", "JP-17"),
    ("JP-17-463", "Noto", "JP-17"),
    ("JP-13-101", "Chiyoda", "JP-13"),
]
CATEGORIES = ["none", "none", "none", "elderly", "elderly", "child", "disabled"]


def salted_hash(kind: str, value: str) -> str:
    salt = get_settings().registry_salt
    if not salt:
        raise RuntimeError("REGISTRY_SALT is not set")
    return hmac.new(salt.encode(), f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()


def synthetic_households(count: int = 30, seed: int = 17) -> List[dict]:
    """Deterministic synthetic people, with three fraud fixtures at the end."""
    rng = random.Random(seed)
    rows = []
    for i in range(1, count + 1):
        zone = ZONES[i % len(ZONES)][0]
        rows.append(
            dict(
                key=f"HH-{i:03d}",
                national_id=f"SYN-{rng.randrange(10**11, 10**12)}",
                zone_code=zone,
                address=f"{rng.randrange(1, 40)}-{rng.randrange(1, 20)} {zone} block {rng.randrange(1, 9)}",
                members=rng.choice([1, 1, 2, 2, 3, 4, 5]),
                category=rng.choice(CATEGORIES),
                prior_disasters=rng.choice([0, 0, 0, 1]),
            )
        )
    # Fraud fixtures for the pre-check (checkpoint 5): a duplicate identity and address stacking.
    rows.append({**rows[0], "key": "HH-DUP", "address": "9-9 JP-17-201 block 9"})
    for n in range(4):
        rows.append(dict(key=f"HH-STACK-{n}", national_id=f"SYN-STACK-{n}", zone_code="JP-17-204",
                         address="1-1 JP-17-204 block 1", members=1, category="none", prior_disasters=0))
    return rows


def seed() -> int:
    """Idempotent: zones and households are inserted once."""
    with db.connect() as conn:
        for code, name, prefecture in ZONES:
            conn.execute(
                "INSERT INTO zones (zone_code, name, prefecture) VALUES (%s, %s, %s) "
                "ON CONFLICT (zone_code) DO NOTHING",
                (code, name, prefecture),
            )
        for row in synthetic_households():
            conn.execute(
                "INSERT INTO households (household_hash, national_id_hash, zone_code, address, "
                "members, category, prior_disasters) VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (household_hash) DO NOTHING",
                (
                    salted_hash("household", row["key"]),
                    salted_hash("nid", row["national_id"]),
                    row["zone_code"],
                    row["address"],
                    row["members"],
                    row["category"],
                    row["prior_disasters"],
                ),
            )
        return conn.execute("SELECT count(*) AS n FROM households").fetchone()["n"]

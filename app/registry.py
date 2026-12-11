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

# Municipal codes of Japan: five wards of Osaka on Osaka Bay, where the typhoon makes landfall,
# and one ward on Tokyo Bay, outside the prefecture's own relief budget.
ZONES = [
    ("JP-27-104", "Konohana", "JP-27"),
    ("JP-27-107", "Minato", "JP-27"),
    ("JP-27-125", "Suminoe", "JP-27"),
    ("JP-27-108", "Taisho", "JP-27"),
    ("JP-27-113", "Nishiyodogawa", "JP-27"),
    ("JP-13-108", "Koto", "JP-13"),
    ("FR-75-104", "Paris Centre", "FR-75"),    # outside Japan: wards of the replays of real disasters
    ("BD-60-091", "Sylhet Sadar", "BD-60"),
]
CATEGORIES = ["none", "none", "none", "elderly", "elderly", "child", "disabled"]  # drawn and discarded, see below

# The situation of each synthetic household, in the words a municipal social worker would use on
# a registration form. It replaces the old one-word category, next to the conditions recorded below. Written to fit the household's
# size, ward and history (index = household number - 1). Invented people, like everything here.
SITUATIONS = [
    "Mr Okada, 58, lives alone in a ground-floor flat two streets from the Aji river. He lost the use of his legs "
    "in a dock accident and uses a wheelchair; the lift in his building stops when the power is cut. His sister in "
    "Sakai phones every evening but has no car.",
    "A family of five in a municipal flat on the ninth floor in Nanko: two parents, three children aged 4 to 13, "
    "and no grandparent nearby. The father drives a delivery van and the mother works part-time at a supermarket. "
    "Everyone is in good health and the family owns a car.",
    "Ms Higa, 44, lives alone in a second-floor room above a workshop. She has been deaf since birth and relies on "
    "text messages; sirens and loudspeaker announcements do not reach her. She works full-time at a metal plant and "
    "her employer checks on staff after every warning.",
    "A couple in their thirties with a six-year-old daughter, in a rented flat on the third floor of a reinforced "
    "concrete block. Both parents work, he at a factory, she as a nursery assistant. They have no car but the "
    "evacuation school is five minutes' walk away.",
    "Three generations under one roof: a couple in their fifties, their adult son, and the husband's mother, 86, "
    "who has dementia and cannot be left alone. The house is an old wooden building below sea level, near the "
    "Onagi canal. The son drives and works from home.",
    "Mrs Fujita, 81, a widow, lives alone on the fourth floor of a building without a lift. She walks with a cane "
    "and goes out twice a week. The nearest shop is 1.5 kilometres away and she has no car. Her daughter lives in "
    "Nagoya and visits once a month.",
    "A retired couple, 77 and 74. He needs dialysis three times a week at a clinic across the river, and she no "
    "longer drives. They live on the ground floor of an old wooden house. Their son lives next door and takes them "
    "to appointments.",
    "Mr Nakano, 79, lives alone in a seventh-floor flat in a tower with a generator. He takes insulin that must be "
    "kept cold. A home helper visits three times a week and his neighbours hold a key. He has no smartphone and "
    "follows the news on the radio.",
    "Two parents and two teenagers in their own house, rebuilt in 2015 on raised foundations. The father is a ferry "
    "mechanic, the mother a nurse working night shifts. They have a car, savings and home insurance, and both "
    "grandmothers live within walking distance.",
    "A 26-year-old man who moved from Fukuoka last year for work at a logistics depot. He lives alone in a studio "
    "on the fifth floor of a recent building, is in good health, and cycles to work. He knows few people in the ward.",
    "Ms Tran, 31, a care assistant from Vietnam, lives alone in a small flat on the first floor. She speaks little "
    "Japanese and has no family in the country. She is in good health and has a stable income, but sends most of "
    "her pay home and has few savings.",
    "A single mother with three children aged 2, 5 and 9, in a ground-floor flat beside the Shorenji river. The "
    "youngest has asthma and uses a nebuliser that needs electricity. She works evenings at a restaurant and has no "
    "car. Her own mother lives in Hokkaido.",
    "Two sisters, 83 and 80, who have shared the family house since it was repaired after the 2018 typhoon. The "
    "elder is bedridden after a stroke and the younger cares for her alone. A visiting nurse comes twice a week. "
    "The house is wooden, with the bedroom on the ground floor.",
    "A 35-year-old office worker living alone in a twelfth-floor flat in a building from 2019. She is in good "
    "health, works full-time, has savings and home insurance, and her parents live twenty minutes away by train.",
    "A couple in their forties without children. He drives a lorry and is away four nights a week; she runs a small "
    "okonomiyaki shop on the ground floor of the building they live in. Both are in good health. The shop is their "
    "only income and floods easily.",
    "A father, 49, his wife, and their son, 19, who has an intellectual disability and panics in crowds and "
    "unfamiliar places, so a public shelter is very hard for him. They live on the second floor of a concrete block "
    "and have a car. The mother left her job to care for him full-time.",
    "A couple, their twin babies of eight months, and the wife's father, 72, who is fit and helps with the "
    "children. They live on the sixth floor; the lift stops in a power cut and the pushchair does not fit the "
    "stairs. One salary, a car, and little set aside.",
    "A grandmother, 75, raising two grandchildren aged 8 and 11 since their parents died. She has a heart condition "
    "and a small pension. Their wooden house lost its roof in 2018 and the repair loan is not paid off. A neighbour "
    "drives them when needed.",
    "Mr and Mrs Mori, both 68. He is blind and she is his only guide outside the flat. They live on the third floor "
    "with a working lift, in a building whose residents' association pairs each elderly household with a volunteer. "
    "They have no car.",
    "Mr Ishii, 62, lives alone in a single room in a lodging house. He depends on an oxygen concentrator at night "
    "after a lung disease and has no backup battery. He has no family he is in touch with and lives on welfare "
    "payments.",
    "A couple and their daughter, 15. The parents both work at the shipyard and the family has lived in the ward "
    "for three generations; uncles and cousins live in the same street. Their flat is on the fourth floor of a "
    "concrete building. Everyone is in good health.",
    "A mother, 88, and her son, 61, who cares for her full-time. She uses a wheelchair and cannot climb stairs; "
    "their flat is on the second floor of a building without a lift, so he carries her down. He has back pain "
    "himself. A day-care centre takes her twice a week.",
    "A couple and their newborn, three weeks old, in a flat on the ground floor near the Sumida river. The mother "
    "is recovering from a caesarean and cannot carry loads. The father works shifts at a warehouse. Her parents "
    "live upstairs in the same building.",
    "Three students from Nepal sharing a two-room flat above a shop that flooded in 2018. They speak little "
    "Japanese, work part-time in convenience stores, and have no relatives in Japan. All three are in good health "
    "and have smartphones with the city's alert app.",
    "Mrs Kimura, 90, lives alone in the house where she was born. She is hard of hearing and rarely leaves home. "
    "In 2018 she refused to evacuate and was found two days later. Her care worker comes every morning; she has no "
    "phone except a landline.",
    "Two brothers, 24 and 27, who share a flat on the eighth floor. Both work full-time, one in IT and one as a "
    "cook, and are in good health. They have a car and their parents live in the next ward.",
    "A family of five from Okinawa: parents, two children aged 7 and 10, and a grandfather, 79, who walks with a "
    "frame. They live in a terraced wooden house on a narrow lane that fire engines cannot enter. The father's work "
    "at the docks is paid by the day.",
    "A single father with four children aged 3 to 14, in a ground-floor municipal flat that was flooded in 2018. He "
    "works nights at a bakery, so the eldest looks after the others in the evening. The family has no car. The "
    "children's aunt "
    "lives nearby and helps at weekends.",
    "A couple in their thirties and a son, 4. Both parents have office jobs and work from home two days a week. "
    "They own a flat on the tenth floor of a building with a generator and a stock of water, and have savings and "
    "insurance.",
    "Mr Sasaki, 70, and his wife, 69, both retired and in good health. They live on the fifth floor with a lift and "
    "take part in the ward's disaster drills; he is a volunteer for the residents' association. Their pension is "
    "modest but regular, and they have a car.",
]
# The conditions recorded for each household, by code (rules.yaml, needs.conditions). This is the
# structured record the need score is computed from; the paragraph above is what the checking
# agents compare it with. Two records are wrong on purpose, so the check has something to find:
# household 10 claims a chronic condition its paragraph does not show, and household 15's record
# misses the low income its paragraph states.
CONDITIONS = [
    ["wheelchair", "flood_exposed"],  # 1
    [],  # 2
    ["deaf"],  # 3
    ["no_car", "resilient_building"],  # 4
    ["dementia", "aged_80", "flood_exposed", "wooden_house"],  # 5
    ["walking_aid", "aged_80", "rarely_outside", "no_lift", "no_car", "far_from_shops"],  # 6
    ["medical_equipment", "family_nearby", "flood_exposed", "wooden_house", "no_car"],  # 7
    ["cold_medicine", "no_mobile_phone", "regular_visits", "resilient_building"],  # 8
    ["family_nearby", "resilient_building", "savings_or_insurance"],  # 9
    ["chronic_condition"],  # 10
    ["no_family", "language_barrier", "low_income"],  # 11
    ["medical_equipment", "single_parent", "flood_exposed", "no_car"],  # 12
    ["bedridden", "aged_80", "sole_carer", "regular_visits", "flood_exposed", "wooden_house"],  # 13
    ["family_nearby", "savings_or_insurance"],  # 14
    ["flood_exposed"],  # 15
    ["cognitive_disability", "resilient_building"],  # 16
    ["infant", "low_income"],  # 17
    ["chronic_condition", "sole_carer", "wooden_house", "low_income"],  # 18
    ["blind", "sole_carer", "regular_visits", "no_car"],  # 19
    ["medical_equipment", "chronic_condition", "no_family", "low_income"],  # 20
    ["family_nearby", "resilient_building"],  # 21
    ["wheelchair", "aged_80", "sole_carer", "regular_visits", "no_lift"],  # 22
    ["infant", "family_nearby", "flood_exposed"],  # 23
    ["no_family", "language_barrier"],  # 24
    ["deaf", "aged_80", "rarely_outside", "no_mobile_phone", "regular_visits"],  # 25
    ["family_nearby"],  # 26
    ["walking_aid", "wooden_house", "no_vehicle_access", "low_income"],  # 27
    ["single_parent", "family_nearby", "flood_exposed", "no_car"],  # 28
    ["resilient_building", "savings_or_insurance"],  # 29
    [],  # 30
]
UNDESCRIBED = "Registered by post. The form gives no detail on health, housing, work or relatives."


def salted_hash(kind: str, value: str) -> str:
    salt = get_settings().registry_salt
    if not salt:
        raise RuntimeError("REGISTRY_SALT is not set")
    return hmac.new(salt.encode(), f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()


HOME = 6      # the wards of Japan, first in ZONES
ABROAD = 4    # households registered in each ward outside Japan


def synthetic_households(count: int = 30, seed: int = 17) -> List[dict]:
    """Deterministic synthetic people, with three fraud fixtures at the end."""
    rng = random.Random(seed)
    rows = []
    for i in range(1, count + 1):
        zone = ZONES[i % HOME][0]   # the first households stay where they were seeded, in Japan
        rows.append(
            dict(
                key=f"HH-{i:03d}",
                national_id=f"SYN-{rng.randrange(10**11, 10**12)}",
                zone_code=zone,
                address=f"{rng.randrange(1, 40)}-{rng.randrange(1, 20)} {zone} block {rng.randrange(1, 9)}",
                members=rng.choice([1, 1, 2, 2, 3, 4, 5]),
                # The registry once drew a one-word category here. The draw is kept and thrown away
                # so that every other value stays what it was in databases already seeded.
                _was_category=rng.choice(CATEGORIES),
                prior_disasters=rng.choice([0, 0, 0, 1]),
                situation=SITUATIONS[i - 1] if i <= len(SITUATIONS) else UNDESCRIBED,
                conditions=list(CONDITIONS[i - 1]) if i <= len(CONDITIONS) else [],
            )
        )
        rows[-1].pop("_was_category")
    # Fraud fixtures for the pre-check: address stacking, and a duplicate identity. The duplicate
    # is household 1 (Minato, Osaka) registered a second time in Koto, Tokyo: one person trying to
    # be paid in two disaster areas.
    rows.append({**rows[0], "key": "HH-DUP", "zone_code": "JP-13-108", "address": "9-9 JP-13-108 block 9"})
    for n in range(4):
        rows.append(dict(key=f"HH-STACK-{n}", national_id=f"SYN-STACK-{n}", zone_code="JP-27-125",
                         address="1-1 JP-27-125 block 1", members=1, prior_disasters=0,
                         situation=UNDESCRIBED, conditions=[]))
    for code, name, _ in ZONES[HOME:]:
        for n in range(1, ABROAD + 1):
            rows.append(dict(key=f"HH-{code}-{n}", national_id=f"SYN-{code}-{n}", zone_code=code,
                             address=f"{n}-{n + 2} {code} block {n}", members=(1, 2, 4, 3)[n - 1], prior_disasters=0,
                             situation=UNDESCRIBED, conditions=[]))
    return rows


def require_current() -> None:
    """Stop on a database seeded for another scenario (the wards changed with the typhoon):
    its households would stay in zones this registry no longer has."""
    known = {code for code, _, _ in ZONES}
    stale = sorted(r["zone_code"] for r in db.query("SELECT zone_code FROM zones") if r["zone_code"] not in known)
    if stale:
        raise SystemExit(
            f"This database was created for an earlier scenario (zones {', '.join(stale)}). Recreate it, "
            "then run bootstrap again:\n    docker compose down -v && docker compose up -d db\n"
            "The accounts in .secrets are kept and reused.")


def seed() -> int:
    """Idempotent: zones and households are inserted once."""
    require_current()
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
                "members, situation, conditions, prior_disasters) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                # A household seeded before situations or conditions existed gets them; one that
                # has a paragraph keeps its record (it may have been corrected since).
                "ON CONFLICT (household_hash) DO UPDATE SET situation = EXCLUDED.situation, "
                "conditions = EXCLUDED.conditions WHERE households.situation = '' "
                "OR (households.conditions = '{}' AND households.need_check IS NULL)",
                (
                    salted_hash("household", row["key"]),
                    salted_hash("nid", row["national_id"]),
                    row["zone_code"],
                    row["address"],
                    row["members"],
                    row["situation"],
                    row["conditions"],
                    row["prior_disasters"],
                ),
            )
        return conn.execute("SELECT count(*) AS n FROM households").fetchone()["n"]

from pathlib import Path

from app.fraud.precheck import evaluate
from app.rules.engine import load_rules

RULES = load_rules(Path(__file__).resolve().parent.parent / "rules.yaml")


def h(i, nid=None, address=None, wallet=None, zone="JP-27-104"):
    return dict(id=i, national_id_hash=nid or f"nid{i}", zone_code=zone,
                address=address or f"addr{i}", wallet_address=wallet or f"r{i}")


def test_clean_households_pass():
    r = evaluate([h(1), h(2)], set(), RULES)
    assert r[1][0] == r[2][0] == "pass"


def test_duplicate_identity_rejects_the_second_registration_only():
    r = evaluate([h(1, nid="X"), h(2, nid="X")], set(), RULES)
    assert r[1][0] == "pass" and r[2][0] == "reject" and "duplicate_identity" in r[2][2]


def test_shared_wallet_is_held():
    r = evaluate([h(1, wallet="rSAME"), h(2, wallet="rSAME")], set(), RULES)
    assert r[1][0] == r[2][0] == "hold"


def test_address_stacking_is_held_above_the_limit():
    three = evaluate([h(i, address="A") for i in range(1, 4)], set(), RULES)
    assert all(v[0] == "pass" for v in three.values())
    four = evaluate([h(i, address="A") for i in range(1, 5)], set(), RULES)
    assert all(v[0] == "hold" and "address_stacking" in v[2] for v in four.values())


def test_same_street_address_in_another_zone_is_not_stacking():
    rows = [h(i, address="A") for i in range(1, 4)] + [h(9, address="A", zone="JP-13-108")]
    assert all(v[0] == "pass" for v in evaluate(rows, set(), RULES).values())


def test_denylisted_wallet_is_rejected():
    r = evaluate([h(1, wallet="rBAD"), h(2)], {"rBAD"}, RULES)
    assert r[1][0] == "reject" and r[2][0] == "pass"


def test_one_person_registered_in_two_disaster_areas_is_rejected_in_the_second():
    # Two disasters, two areas, one national id: the first registration stands wherever it is.
    r = evaluate([h(1, nid="X", zone="JP-27-107"), h(2, nid="X", zone="JP-13-108")], set(), RULES)
    assert r[1][0] == "pass" and r[2][0] == "reject" and r[2][2] == ["duplicate_identity"]
    # The registry's own fixture is that case: household 1 of Osaka registered again in Tokyo.
    from app import registry
    rows = {row["key"]: row for row in registry.synthetic_households()}
    first, again = rows["HH-001"], rows["HH-DUP"]
    assert first["national_id"] == again["national_id"] and first["zone_code"] != again["zone_code"]

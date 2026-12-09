from decimal import Decimal
from pathlib import Path

import pytest

from app.rules.engine import Household, allocate, load_rules, tier_for

RULES = load_rules(Path(__file__).resolve().parent.parent / "rules.yaml")
NOW = 800_000_000


def hh(**kw):
    base = dict(household_hash="h", zone_code="JP-17-201", members=1, category="none", prior_disasters=0)
    base.update(kw)
    return Household(**base)


def by_layer(allocs):
    return {a.layer: a for a in allocs}


def test_tiers():
    assert tier_for(39.9, RULES)[0] == 0
    assert tier_for(40, RULES)[0] == 1
    assert tier_for(60, RULES)[0] == 2
    assert tier_for(85, RULES) == (3, Decimal("2.0"))


def test_no_payout_below_threshold():
    assert allocate(hh(category="elderly"), 39, RULES, NOW) == []


def test_single_person_tier1_gets_national_and_prefecture_only():
    a = by_layer(allocate(hh(), 45, RULES, NOW))
    assert set(a) == {"NATIONAL", "PREFECTURE"}
    assert a["NATIONAL"].amount == Decimal("500.00")
    assert a["PREFECTURE"].amount == Decimal("200.00")


def test_elderly_repeat_hit_tier3_gets_three_escrows_with_three_expiries():
    a = by_layer(allocate(hh(category="elderly", members=2, prior_disasters=1), 85, RULES, NOW))
    assert set(a) == {"NATIONAL", "PREFECTURE", "NGO"}
    # 500 x 2.0 x 1.25 x 1.2 = 1500
    assert a["NATIONAL"].amount == Decimal("1500.00")
    # 200 x 2.0 x 1.25 x 1.2 = 600
    assert a["PREFECTURE"].amount == Decimal("600.00")
    # 300 x 2.0 x 1.25 x 1.2 = 900, capped at 600
    assert a["NGO"].amount == Decimal("600.00")
    assert a["NATIONAL"].cancel_after == NOW + 600
    assert a["PREFECTURE"].cancel_after == NOW + 420
    assert a["NGO"].cancel_after == NOW + 300
    assert a["NGO"].use == ("shelter", "food")


def test_ngo_needs_tier2_and_a_protected_category():
    assert "NGO" not in by_layer(allocate(hh(category="elderly"), 45, RULES, NOW))
    assert "NGO" not in by_layer(allocate(hh(category="none"), 85, RULES, NOW))
    assert "NGO" in by_layer(allocate(hh(category="child"), 65, RULES, NOW))


def test_prefecture_layer_only_pays_in_its_own_prefecture():
    a = by_layer(allocate(hh(zone_code="JP-13-101"), 85, RULES, NOW))
    assert "PREFECTURE" not in a and "NATIONAL" in a
    # A prefix that merely looks similar must not match (JP-170 is not JP-17).
    assert "PREFECTURE" not in by_layer(allocate(hh(zone_code="JP-170-001"), 85, RULES, NOW))


def test_national_layer_does_not_pay_abroad():
    assert "NATIONAL" not in by_layer(allocate(hh(zone_code="PH-01-001"), 85, RULES, NOW))


def test_household_factor_is_capped():
    a = by_layer(allocate(hh(members=12), 45, RULES, NOW))
    assert a["NATIONAL"].amount == Decimal("1000.00")  # 500 x 1.0 x max 2.0


def test_cap_holds_across_tranches():
    first = by_layer(allocate(hh(category="elderly"), 85, RULES, NOW))["NGO"].amount
    assert first == Decimal("600.00")
    second = by_layer(allocate(hh(category="elderly"), 85, RULES, NOW, {"NGO": first}))
    assert "NGO" not in second  # nothing left under the cap
    partial = by_layer(allocate(hh(category="elderly"), 85, RULES, NOW, {"NGO": Decimal("450")}))
    assert partial["NGO"].amount == Decimal("150.00")


def test_amounts_never_negative_or_zero():
    for score in range(0, 101, 5):
        for members in (1, 3, 9):
            for a in allocate(hh(members=members, category="disabled", prior_disasters=2), score, RULES, NOW,
                              {"NATIONAL": Decimal("1999.999")}):
                assert a.amount > 0


def test_invalid_household_rejected():
    with pytest.raises(ValueError):
        allocate(hh(members=0), 85, RULES, NOW)

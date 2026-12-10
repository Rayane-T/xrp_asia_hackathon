from decimal import Decimal
from pathlib import Path

import pytest

from app.rules.engine import Household, allocate, load_rules, tier_for

RULES = load_rules(Path(__file__).resolve().parent.parent / "rules.yaml")
NOW = 800_000_000


def hh(**kw):
    base = dict(household_hash="h", zone_code="JP-27-104", members=1, category="none", prior_disasters=0)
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
    a = by_layer(allocate(hh(zone_code="JP-13-108"), 85, RULES, NOW))
    assert "PREFECTURE" not in a and "NATIONAL" in a
    # A prefix that merely looks similar must not match (JP-270 is not JP-27).
    assert "PREFECTURE" not in by_layer(allocate(hh(zone_code="JP-270-001"), 85, RULES, NOW))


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


def test_a_second_overlapping_disaster_pays_the_difference_not_a_second_grant():
    # A typhoon at tier 2 gave this household 750 from the national layer (500 x 1.5) and 300 from
    # the prefecture. While those grants are running, a flood reaches the same household.
    held = {"NATIONAL": Decimal("750"), "PREFECTURE": Decimal("300")}
    # Same tier: hit twice, so the 20% repeat top-up applies, and only the difference is paid.
    same = by_layer(allocate(hh(), 65, RULES, NOW, held))
    assert same["NATIONAL"].amount == Decimal("150.00")      # 750 x 1.2 = 900, less the 750 held
    assert same["PREFECTURE"].amount == Decimal("60.00")     # 300 x 1.2 = 360, less the 300 held
    # A weaker second disaster adds nothing: 500 x 1.0 x 1.2 = 600 is already covered.
    assert allocate(hh(), 45, RULES, NOW, held) == []
    # A stronger one tops up to its own amount: 500 x 2.0 x 1.2 = 1200, less the 750 held.
    assert by_layer(allocate(hh(), 85, RULES, NOW, held))["NATIONAL"].amount == Decimal("450.00")
    # Whatever the order of the two disasters, the household never holds more than the cap.
    big = hh(members=5, prior_disasters=1)
    first = by_layer(allocate(big, 85, RULES, NOW))["NATIONAL"].amount
    assert first == Decimal("2000.00") and "NATIONAL" not in by_layer(allocate(big, 85, RULES, NOW, {"NATIONAL": first}))
    # A layer that holds nothing for this household pays its grant, with the top-up.
    assert by_layer(allocate(hh(category="child"), 65, RULES, NOW, held))["NGO"].amount == Decimal("540.00")


def test_amounts_never_negative_or_zero():
    for score in range(0, 101, 5):
        for members in (1, 3, 9):
            for a in allocate(hh(members=members, category="disabled", prior_disasters=2), score, RULES, NOW,
                              {"NATIONAL": Decimal("1999.999")}):
                assert a.amount > 0


def test_invalid_household_rejected():
    with pytest.raises(ValueError):
        allocate(hh(members=0), 85, RULES, NOW)

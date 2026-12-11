from decimal import Decimal
from pathlib import Path

import pytest

from app.rules.engine import (Household, allocate, load_rules, need_baseline, need_breakdown, need_factor,
                              need_score, tier_for)

RULES = load_rules(Path(__file__).resolve().parent.parent / "rules.yaml")
NOW = 800_000_000
# One person has a baseline of 45. These records bring it to 55 and to 60 or more.
AT_55 = ("wheelchair", "wooden_house")                       # +6 +4
AT_61 = ("wheelchair", "wooden_house", "no_lift")            # +6 +4 +6


def hh(**kw):
    base = dict(household_hash="h", zone_code="JP-27-104", members=1, conditions=(), prior_disasters=0)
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
    assert allocate(hh(conditions=AT_61), 39, RULES, NOW) == []


def test_single_person_tier1_gets_national_and_prefecture_only():
    a = by_layer(allocate(hh(), 45, RULES, NOW))
    assert set(a) == {"NATIONAL", "PREFECTURE"}
    assert a["NATIONAL"].amount == Decimal("500.00")
    assert a["PREFECTURE"].amount == Decimal("200.00")


def test_high_need_repeat_hit_tier3_gets_three_escrows_with_three_expiries():
    # Two members, hit before: baseline 45; bedridden +9, wooden house +4, no car +3: need 61.
    a = by_layer(allocate(hh(conditions=("bedridden", "wooden_house", "no_car"), members=2, prior_disasters=1),
                          85, RULES, NOW))
    assert set(a) == {"NATIONAL", "PREFECTURE", "NGO"}
    # 500 x 2.0 x 1.25 (two members) x 1.2 (hit before) x 1.25 (need 61) = 1875
    assert a["NATIONAL"].amount == Decimal("1875.00")
    # 200 x 2.0 x 1.25 x 1.2 x 1.25 = 750
    assert a["PREFECTURE"].amount == Decimal("750.00")
    # 300 x 2.0 x 1.25 x 1.2 x 1.25 = 1125, capped at 600
    assert a["NGO"].amount == Decimal("600.00")
    assert a["NATIONAL"].cancel_after == NOW + 600
    assert a["PREFECTURE"].cancel_after == NOW + 420
    assert a["NGO"].cancel_after == NOW + 300
    assert a["NGO"].use == ("shelter", "food")


def test_ngo_needs_tier2_and_a_need_score_at_its_floor():
    assert "NGO" not in by_layer(allocate(hh(conditions=AT_61), 45, RULES, NOW))
    assert "NGO" not in by_layer(allocate(hh(), 85, RULES, NOW))                         # nothing on record: 45
    assert "NGO" not in by_layer(allocate(hh(conditions=("wheelchair", "no_car")), 85, RULES, NOW))  # 54
    assert "NGO" in by_layer(allocate(hh(conditions=AT_55), 65, RULES, NOW))


def test_the_baseline_is_made_of_the_registry_variables_only():
    assert need_baseline(2, 0, RULES) == (40.0, ["base 40"])
    assert need_baseline(1, 0, RULES)[0] == 45 and need_baseline(4, 0, RULES)[0] == 45
    score, basis = need_baseline(1, 2, RULES)
    assert score == 50 and basis == ["base 40", "one person +5", "hit by an earlier disaster +5"]


def test_the_need_score_is_the_baseline_plus_the_points_of_each_recorded_condition():
    score, lines = need_breakdown(1, 0, ["no_lift", "aged_80", "regular_visits"], RULES)
    assert score == 45 + 6 + 4 - 3
    assert lines == ["base 40", "one person +5", "A member aged 80 or more +4", "Upper floor without a lift +6",
                     "A helper, nurse or volunteer visits regularly -3"]
    # Same record, same score, whatever the order, and a condition counts once.
    assert need_score(hh(conditions=("aged_80", "no_lift", "regular_visits", "no_lift")), RULES) == score
    # A code the rules do not list adds nothing, and the score stays between 0 and 100.
    assert need_score(hh(conditions=("made_up",)), RULES) == 45
    assert need_score(hh(conditions=tuple(RULES["needs"]["conditions"])), RULES) == 100
    assert need_score(hh(), RULES) == 45
    assert all(isinstance(c["points"], (int, float)) and c["subject"] in ("health", "isolation", "access")
               for c in RULES["needs"]["conditions"].values())


def test_the_need_factor_is_the_highest_step_reached():
    assert [need_factor(n, RULES) for n in (0, 49.9, 50, 59.9, 60, 100)] == [
        Decimal("1.0"), Decimal("1.0"), Decimal("1.1"), Decimal("1.1"), Decimal("1.25"), Decimal("1.25")]
    plain = by_layer(allocate(hh(members=2), 45, RULES, NOW))["NATIONAL"].amount
    assert plain == Decimal("625.00")                                     # 500 x 1.25, need 40
    ten = by_layer(allocate(hh(members=2, conditions=("wheelchair", "wooden_house")), 45, RULES, NOW))
    assert ten["NATIONAL"].amount == Decimal("687.50")                    # need 50: x 1.1
    twenty = by_layer(allocate(hh(members=2, conditions=("wheelchair", "wooden_house", "no_lift", "no_car",
                                                         "deaf")), 45, RULES, NOW))
    assert twenty["NATIONAL"].amount == Decimal("781.25")                 # need 64: x 1.25
    eased = by_layer(allocate(hh(members=2, conditions=("family_nearby", "savings_or_insurance")), 45, RULES, NOW))
    assert eased["NATIONAL"].amount == plain                              # a low score never cuts the grant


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
    first = by_layer(allocate(hh(conditions=AT_61), 85, RULES, NOW))["NGO"].amount
    assert first == Decimal("600.00")
    second = by_layer(allocate(hh(conditions=AT_61), 85, RULES, NOW, {"NGO": first}))
    assert "NGO" not in second  # nothing left under the cap
    partial = by_layer(allocate(hh(conditions=AT_61), 85, RULES, NOW, {"NGO": Decimal("450")}))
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
    # 300 x 1.5 x 1.2 (hit twice) x 1.1 (need 55) = 594
    assert by_layer(allocate(hh(conditions=AT_55), 65, RULES, NOW, held))["NGO"].amount == Decimal("594.00")


def test_amounts_never_negative_or_zero():
    for score in range(0, 101, 5):
        for members in (1, 3, 9):
            for a in allocate(hh(members=members, conditions=AT_61, prior_disasters=2), score, RULES, NOW,
                              {"NATIONAL": Decimal("1999.999")}):
                assert a.amount > 0


def test_invalid_household_rejected():
    with pytest.raises(ValueError):
        allocate(hh(members=0), 85, RULES, NOW)

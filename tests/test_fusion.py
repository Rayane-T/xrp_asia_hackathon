from pathlib import Path

from app.oracle import attest, fusion, simulate
from app.rules.engine import load_rules

RULES = load_rules(Path(__file__).resolve().parent.parent / "rules.yaml")
W = RULES["hazards"]["earthquake"]["weights"]


def test_weighted_mean():
    assert fusion.fuse({"primary": 85, "confirm": 80, "reports": 90}, W) == 84.5


def test_abstention_is_not_a_zero():
    assert fusion.fuse({"primary": 85, "confirm": 80, "reports": None}, W) == 83.12


def test_broken_sensor_is_set_aside_instead_of_dragging_the_score_down():
    assert fusion.fuse({"primary": 100, "confirm": 2, "reports": 95}, W) == round((0.5 * 100 + 0.2 * 95) / 0.7, 2)


def test_lone_alarmist_is_set_aside_instead_of_pushing_the_score_up():
    assert fusion.fuse({"primary": 5, "confirm": 8, "reports": 100}, W) == round((0.5 * 5 + 0.3 * 8) / 0.8, 2)


def test_two_sources_that_disagree_give_no_score():
    assert fusion.fuse({"primary": 90, "confirm": 20, "reports": None}, W) is None
    assert fusion.fuse({"primary": 0, "confirm": 50, "reports": 100}, W) is None


def test_one_source_alone_gives_no_score():
    assert fusion.fuse({"primary": 100, "confirm": None, "reports": None}, W) is None
    assert fusion.zone_scores({"primary": {"JP-17-201": 100}}, W) == {}


def test_zone_code_round_trips_through_the_oracle_asset_field():
    for zone in ("JP-17-201", "PH-01-001"):
        asset = attest.zone_to_asset(zone)
        assert len(asset) == 40 and attest.asset_to_zone(asset) == zone


def test_simulated_sources_are_independent_and_replayable():
    a = simulate.earthquake({"JP-17-201": "6+", "JP-17-202": "5-"}, RULES, seed="x")
    b = simulate.earthquake({"JP-17-201": "6+", "JP-17-202": "5-"}, RULES, seed="x")
    assert a == b
    assert a["primary"]["JP-17-201"] == 85 and a["confirm"] != a["primary"] != a["reports"]
    s = fusion.zone_scores(a, W)
    assert 78 <= s["JP-17-201"] <= 92 and 40 <= s["JP-17-202"] < 60


def test_every_hazard_has_weights_levels_and_reaches_the_top_tier():
    for name, h in RULES["hazards"].items():
        assert abs(sum(h["weights"].values()) - 1) < 1e-9, name
        scores = [fusion.level_subscore(name, lv["key"], RULES) for lv in h["levels"]]
        assert scores == sorted(scores) and scores[0] >= fusion.TRIGGER and scores[-1] == 100, name


def test_measurement_scale_is_linear_between_points_and_clamped():
    assert fusion.measure_subscore("flood", 50, RULES) == 0          # below the first point
    assert fusion.measure_subscore("flood", 150, RULES) == 40
    assert fusion.measure_subscore("flood", 200, RULES) == 50        # halfway between 150 and 250
    assert fusion.measure_subscore("flood", 2000, RULES) == 100      # clamped
    assert fusion.measure_subscore("heatwave", 34, RULES) == 75
    assert fusion.measure_subscore("cyclone", 44, RULES) == 80


def test_unknown_level_scores_zero():
    assert fusion.level_subscore("flood", "7", RULES) == 0


def test_flood_simulation_uses_the_flood_scale():
    r = simulate.event("flood", {"JP-17-201": "400"}, RULES, seed="f")
    assert r["primary"]["JP-17-201"] == 80

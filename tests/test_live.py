"""The live view's drawing: which colour a ward takes, and where it sits on the map."""
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.api import live
from app.rules import engine

RULES = engine.load_rules(Path(__file__).parent / "rules_fast.yaml")
TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "web" / "templates"


def test_a_ward_is_paid_only_on_the_watchs_go_verdict():
    assert live.state("earthquake here now") == "paid"
    assert live.state("stronger now: tier 1 to 2 in TY-SIM-1") == "paid"
    assert live.state("intensity reported by the agency, the USGS has no such earthquake: not paid") == "partial"
    assert live.state("no flood") == "quiet" and live.state("") == "quiet"


def test_every_covered_ward_is_drawn_inside_its_citys_panel_and_no_two_names_overlap():
    panels = live.wards(RULES, {"JP-27-104": "Konohana"}, {"JP-27-104": {"state": "paid", "official": 6.0, "measured": 6}})
    drawn = [w for p in panels for w in p["wards"]]
    assert {w["zone"] for w in drawn} == set(live_zones())
    for p in panels:
        ys = [w["label_y"] for w in p["wards"]]
        assert all(b - a >= live.LABEL_GAP for a, b in zip(ys, ys[1:]))
        for w in p["wards"]:
            assert p["x"] < w["x"] < w["label_x"] < p["x"] + p["width"] and 0 < w["label_y"] < live.HEIGHT
    konohana = next(w for w in drawn if w["zone"] == "JP-27-104")
    assert (konohana["name"], konohana["state"], konohana["official"], konohana["measured"]) == ("Konohana", "paid", "6", "6")
    assert all(w["state"] == "quiet" and not w["read"] for w in drawn if w["zone"] != "JP-27-104")


def live_zones():
    return [z for z, place in RULES["oracle"]["instruments"]["zones"].items() if place.get("at")]


def test_the_coordinator_templates_compile_and_each_tab_keeps_only_its_sections():
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html"]))
    env.get_template("_live.html")
    common = dict(positions=[], watch_checks=[], disasters=[], jobs={}, protocol=[], zones=[], states=[], queue=[],
                  posthoc=[], demo=False, screening={"enabled": False}, watch_every=0, watch_sources="", watch_max_age=30, explorer="",
                  review={"hold_gap": 30, "hold_tier_jump": 2, "council": {"members": [], "quorum": 2}})
    page = env.get_template("_coordinator.html")
    everything = page.render(**common)
    assert all(t in everything for t in ("Donor pool", "Typhoon watch", "Disasters", "Fraud queue"))
    fraud = page.render(tab="fraud", **common)
    assert "Fraud queue" in fraud and "After payout" in fraud and "Donor pool" not in fraud and "Typhoon watch" not in fraud
    reviews = page.render(tab="reviews", **common)
    assert "Disasters" in reviews and "Oracle agents" in reviews and "Fraud queue" not in reviews

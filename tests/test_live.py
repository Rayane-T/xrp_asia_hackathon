"""The live view: which colour a ward takes, and the figures the animated scene is drawn from."""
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


def test_the_scene_gives_every_covered_ward_its_place_and_state_and_how_far_the_play_has_got():
    check = {"label": "2/3 The agency alone", "simulated": True, "at": 1796980000}
    shown = {"JP-27-104": {"state": "partial", "official": 6.5, "measured": 0.0}}
    out = live.scene(RULES, {"JP-27-104": "Konohana"}, shown, check, "earthquake", {"disaster": None})
    assert (out["hazard"], out["step"], out["steps"], out["label"], out["simulated"]) == (
        "earthquake", 2, 3, "The agency alone", True)
    places = {**RULES["oracle"]["instruments"]["zones"], **RULES["oracle"]["instruments"]["replay_zones"]}
    assert {w["zone"] for w in out["wards"]} == {z for z, place in places.items() if place.get("at")}
    konohana = next(w for w in out["wards"] if w["zone"] == "JP-27-104")
    assert (konohana["name"], konohana["state"], konohana["figures"], konohana["city"]) == ("Konohana", "partial", "6.5 · 0", "osaka")
    assert [konohana["lat"], konohana["lon"]] == list(places["JP-27-104"]["at"])
    assert all(w["state"] == "quiet" and w["figures"] == "" for w in out["wards"] if w["zone"] != "JP-27-104")
    assert out["ledger"] == {"disaster": "", "signers": 0, "attested": False, "created": 0, "released": 0, "amount": 0.0}


def test_the_scene_carries_what_the_ledger_holds_and_a_reading_without_steps_counts_as_one():
    held = {"disaster": {"id": "EQ-SIM-1", "simulated": True}, "signers": 2, "attested": True, "created": 15,
            "released": 1, "amount": 6750}
    out = live.scene(RULES, {}, {}, None, "earthquake", held)
    assert out["ledger"] == {"disaster": "EQ-SIM-1", "signers": 2, "attested": True, "created": 15, "released": 1,
                             "amount": 6750.0}
    assert (out["step"], out["steps"], out["at"], out["label"], out["simulated"]) == (1, 1, 0, "EQ-SIM-1", True)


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

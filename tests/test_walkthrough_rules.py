"""The browser walkthrough (demo/index.html) carries its own copy of the rules.

It cannot read rules.yaml (it is one file with no server), so nothing but this test keeps
the two from drifting apart. Everything a donor would call policy is compared: scales,
weights, tiers, household factor, and each donor's conditions. The walkthrough's spending
windows are shorter on purpose (a one-minute demo) and are not compared; the real windows
in days are.
"""
import json
import re
from pathlib import Path

from app.rules import engine as rules_engine

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "demo" / "index.html").read_text()
RULES = rules_engine.load_rules(ROOT / "rules.yaml")


def _block(name: str) -> str:
    """The text of one entry of the page's RULES object, up to the end of its line group."""
    match = re.search(rf"^\s*{name}:\s*\{{(.*?)\}},?\s*$", PAGE, re.M | re.S)
    assert match, f"the walkthrough no longer has a RULES entry named {name}"
    return match.group(1)


def _numbers(js_object: str) -> dict:
    return {k: float(v) for k, v in re.findall(r"(\w+):(-?\d*\.?\d+)", js_object)}


def _array(text: str, key: str):
    match = re.search(rf"{key}:(\[\[.*?\]\])", text, re.S)
    return json.loads(match.group(1)) if match else None


def test_hazards_have_the_same_weights_scales_and_levels():
    page_hazards = re.search(r"hazards:\s*\{(.*?)\n  \},\n  tiers", PAGE, re.S).group(1)
    names = re.findall(r"^\s{4}(\w+):\s*\{label", page_hazards, re.M)
    assert names == list(RULES["hazards"])
    for name, rule in RULES["hazards"].items():
        following = names[names.index(name) + 1:]  # this hazard's text runs up to the next hazard
        text = page_hazards[re.search(rf"^\s{{4}}{name}:", page_hazards, re.M).start():
                            re.search(rf"^\s{{4}}{following[0]}:", page_hazards, re.M).start() if following else None]
        weights = _numbers(re.search(r"weights:\{(.*?)\}", text).group(1))
        assert weights == {k: float(v) for k, v in rule["weights"].items()}, name
        assert _array(text, "scale") == [list(p) for p in rule["scale"]], name
        levels = _array(text, "levels")
        assert [lv[0] for lv in levels] == [str(lv["key"]) for lv in rule["levels"]], name
        assert [lv[1] for lv in levels] == [lv["label"] for lv in rule["levels"]], name


def test_tiers_and_household_factor_are_the_same():
    tiers = re.search(r"tiers:\[(.*?)\],", PAGE).group(1)
    page_tiers = [_numbers(t) for t in re.findall(r"\{(.*?)\}", tiers)]
    assert page_tiers == [{"min": float(t["min"]), "tier": float(t["tier"]), "mult": float(t["multiplier"])}
                          for t in RULES["tiers"]]
    line = _numbers(re.search(r"perExtraMember:.*", PAGE).group(0))
    assert line["perExtraMember"] == RULES["household_factor"]["per_extra_member"]
    assert line["maxFactor"] == RULES["household_factor"]["max_factor"]
    assert line["repeatTopup"] == RULES["repeat_topup"]


def test_donors_have_the_same_conditions():
    page_donors = re.search(r"donors:\{(.*?)\n  \},", PAGE, re.S).group(1)
    assert re.findall(r"^\s*([A-Z]+):\{label", page_donors, re.M) == list(RULES["donors"])
    for layer, rule in RULES["donors"].items():
        text = re.search(rf"{layer}:\{{(.*?)\}},?\s*$", page_donors, re.M).group(1)
        n = _numbers(text)
        assert (n["minTier"], n["base"], n["cap"], n["days"]) == (
            rule["min_tier"], rule["base_grant"], rule["household_cap"], rule["window"]["real_days"]), layer
        floor = re.search(r"minNeed:(null|[\d.]+)", text).group(1)
        assert (None if floor == "null" else float(floor)) == rule["who"].get("min_need"), layer
        assert rule["who"].get("any") or "min_need" in rule["who"], layer
        where = re.search(r'where:(.*?), minNeed', text).group(1)
        if rule["where"].get("any"):
            assert where == "()=>true", layer
        else:
            prefix = rule["where"].get("prefecture") or rule["where"].get("country")
            assert where == f'z=>z.startsWith("{prefix}")', layer


def test_fraud_and_trigger_constants_are_the_same():
    posthoc = _numbers(re.search(r"posthoc:\{(.*?)\}", PAGE).group(1))
    assert posthoc["minSources"] == RULES["fraud"]["posthoc"]["fan_in_min_sources"]
    assert posthoc["minAmount"] == RULES["fraud"]["posthoc"]["min_amount"]
    constants = _numbers(re.search(r"const TRIGGER.*", PAGE).group(0).replace(" = ", ":"))
    from app.oracle import agents, fusion
    assert constants["TRIGGER"] == fusion.TRIGGER == min(t["min"] for t in RULES["tiers"])
    assert constants["OUTLIER"] == fusion.OUTLIER_TOLERANCE
    assert constants["DISSENT"] == agents.DISSENT_TOLERANCE



def test_need_factor_and_need_scores_are_the_ones_the_rules_and_the_scripted_committee_give(monkeypatch):
    assert json.loads(re.search(r"needFactor:(\[\[.*?\]\])", PAGE).group(1)) == [list(s) for s in RULES["needs"]["factor"]]
    from app import registry
    from app.needs import committee
    monkeypatch.setenv("REGISTRY_SALT", "walkthrough")
    specialists, challenger = committee.config(RULES)
    raw = re.findall(r'\[(\d+),"(JP-\d\d-\d\d\d)",(\d+),([\d.]+),(\d)', re.search(r"const RAW = (.*?);\n", PAGE, re.S).group(1))
    rows = registry.synthetic_households()
    assert len(raw) == len(rows) == 35
    for (number, zone, members, need, prior), row in zip(raw, rows):
        assert (zone, int(members), int(prior)) == (row["zone_code"], row["members"], row["prior_disasters"]), number
        case = committee.build_case(number, zone, row["members"], row["prior_disasters"], row["situation"], RULES)
        assert committee.run(case, specialists, challenger, committee.ScriptedVoice()).score == float(need), number

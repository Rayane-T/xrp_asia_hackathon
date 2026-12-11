"""The typhoon watch: both signals at the same moment, or nothing."""
import os
import time

from app.oracle import sources, watch
from app.rules import engine as rules_engine

RULES = rules_engine.load_rules(os.environ["RULES_PATH"])
BAY = ["JP-27-104", "JP-27-107", "JP-27-108", "JP-27-113", "JP-27-125"]
NOBODY = lambda hazard, rules: {}


def recorder(sent):
    def attest(disaster_id, hazard, readings, basis, simulated):
        sent.append({"id": disaster_id, "hazard": hazard, "readings": readings, "basis": basis, "simulated": simulated})
        return {"attested": True, "signers": ["AgentA", "AgentB"], "summary": {"created": 7}}
    return attest


def test_a_ward_goes_to_the_committee_only_when_both_signals_reach_the_trigger():
    go, why = watch.decide({"primary": {"A": 60, "B": 60, "C": 0, "D": 10, "F": 70, "G": 80},
                            "confirm": {"A": 55, "B": 12, "C": 70, "D": 5, "E": 90, "G": 80}}, {"G": "TY-LIVE-1"})
    assert go == ["A"]
    assert "wind is not there yet" in why["B"] and "without a typhoon bulletin" in why["C"] and why["D"] == "no typhoon"
    assert why["E"] == "no official reading" and why["F"] == "no current wind reading" and "TY-LIVE-1" in why["G"]


def test_the_played_typhoon_is_attested_at_landfall_only_and_never_twice(monkeypatch):
    monkeypatch.delenv("WELLBIAN_API_KEY", raising=False)
    sent = []
    checks = watch.play(RULES, pause=0, attest=recorder(sent), running=NOBODY)
    assert [c["outcome"] for c in checks[:3]] == ["nothing to attest"] * 3
    assert checks[0]["zones"]["JP-27-104"]["verdict"] == "no typhoon"
    assert "wind is not there yet" in checks[1]["zones"]["JP-27-104"]["verdict"]
    assert checks[2]["zones"]["JP-27-104"]["verdict"] == "no official reading" and "300 minutes old" in checks[2]["notes"][0]
    assert checks[3]["outcome"] == "attested by AgentA, AgentB; 7 escrows created"
    [attestation] = sent                                         # one attestation for the four readings
    assert attestation["simulated"] and attestation["id"].startswith("TY-SIM-") and attestation["hazard"] == "typhoon"
    assert set(attestation["readings"]["primary"]) == set(attestation["readings"]["confirm"]) == set(BAY)  # not Tokyo
    assert all(v >= 40 for role in ("primary", "confirm") for v in attestation["readings"][role].values())
    assert "TC2699" in attestation["basis"]["primary"]["bulletins"]["JP-27-104"]
    assert checks[3]["zones"]["JP-13-108"]["verdict"] == "no typhoon"
    # the typhoon is still there at the next reading: the wards it already pays are not attested again
    client, agency = watch.simulated_clients(watch.STEPS[-1], time.time())
    again = watch.tick(RULES, client, agency, simulated=True, attest=recorder(sent),
                       running=lambda hazard, rules: {z: attestation["id"] for z in BAY}, rise=lambda *a: None)
    assert again["outcome"] == "nothing to attest" and len(sent) == 1
    assert watch.checks()[-1] is again


def test_a_provider_that_fails_is_a_reading_with_no_result_not_a_stopped_watch(monkeypatch):
    monkeypatch.delenv("WELLBIAN_API_URL", raising=False)
    check = watch.tick(RULES, attest=recorder([]), running=NOBODY)
    assert check["outcome"].startswith("no reading: wellbian is not configured")


def test_the_watch_runs_only_when_switched_on_and_never_faster_than_the_rules_allow(monkeypatch):
    monkeypatch.delenv("WATCH_EVERY_SECONDS", raising=False)
    assert watch.interval(RULES) == 0
    monkeypatch.setenv("WATCH_EVERY_SECONDS", "5")
    assert watch.interval(RULES) == RULES["oracle"]["watch"]["min_seconds"] == 60
    monkeypatch.setenv("WATCH_EVERY_SECONDS", "600")
    assert watch.interval(RULES) == 600


def test_jebi_is_attested_at_the_first_reading_where_the_airport_wind_joins_the_agency_track(monkeypatch):
    monkeypatch.delenv("WELLBIAN_API_KEY", raising=False)
    sent = []
    running = lambda hazard, rules: {z: sent[0]["id"] for z in BAY} if sent else {}
    checks = watch.replay_jebi(RULES, pause=0, attest=recorder(sent), running=running, rise=lambda *a: None)
    ward = [c["zones"]["JP-27-104"] for c in checks]
    assert [z["measured"] for z in ward] == [5.7, 13.9, 19.5, 23.7, 29.3, 41.2]       # Kansai airport, m/s
    assert [z["verdict"] for z in ward[:2]] == ["no typhoon"] * 2                      # 09:00 and 11:00 in Osaka
    assert all("wind is not there yet" in z["verdict"] for z in ward[2:4])             # 12:00 and 13:00: inside the track's storm area
    assert ward[4]["verdict"] == "typhoon here now" and "already in" in ward[5]["verdict"]
    assert [bool(c["disaster"]) for c in checks] == [False, False, False, False, True, False]
    [attestation] = sent
    assert attestation["simulated"] and set(attestation["readings"]["primary"]) == set(BAY)   # the five bay wards, not Tokyo
    assert "jma best track 1821 JEBI, analysis of 2018-09-04T04:00Z" in attestation["basis"]["primary"]["bulletins"]["JP-27-104"]
    assert "13:15" in checks[4]["label"] and checks[4]["replayed"] == 1536034500 and abs(checks[4]["at"] - time.time()) < 60


def test_a_typhoon_that_strengthens_on_wards_it_already_pays_asks_for_one_review_and_no_new_disaster(monkeypatch):
    monkeypatch.delenv("WELLBIAN_API_KEY", raising=False)
    sent, asked = [], []
    running = lambda hazard, rules: {z: sent[0]["id"] for z in BAY} if sent else {}

    def rise(disaster_id, readings, basis, rules):
        asked.append((disaster_id, readings))
        from app.oracle import review
        decision = review.decide_early({z: 56.5 for z in BAY}, readings, rules["oracle"]["revision_weights"], rules)
        return {"attested": True, "signers": ["AgentA", "AgentB"], "raised": decision.raised, "summary": {"created": 9}}

    checks = watch.replay_jebi(RULES, pause=0, attest=recorder(sent), running=running, rise=rise)
    assert len(sent) == 1 and len(asked) == 1                    # one disaster, one review, at the last reading
    disaster, readings = asked[0]
    assert disaster == sent[0]["id"] and set(readings) == {"primary", "confirm"}          # the instruments, no ground report
    assert set(readings["primary"]) == set(BAY) and all(v == 74.9 for v in readings["confirm"].values())
    last = checks[5]
    assert last["outcome"] == f"{disaster} raised to a higher tier in 5 wards by AgentA, AgentB; 9 escrows created"
    assert last["zones"]["JP-27-113"]["verdict"] == f"stronger now: tier 1 to 2 in {disaster}" and not last["disaster"]
    assert last["zones"]["JP-13-108"]["verdict"] == "no typhoon"


def test_a_disaster_that_cannot_be_reviewed_does_not_stop_the_reading(monkeypatch):
    monkeypatch.delenv("WELLBIAN_API_KEY", raising=False)
    client, agency = watch.simulated_clients(watch.STEPS[-1], time.time())

    def broken(*args):
        raise PermissionError("attestation is not in a validated ledger")

    check = watch.tick(RULES, client, agency, simulated=True, attest=recorder([]),
                       running=lambda hazard, rules: {z: "TY-OLD-1" for z in BAY}, rise=broken)
    assert check["outcome"] == "nothing to attest" and "TY-OLD-1: no review asked (PermissionError)" in check["notes"]
    assert "followed by its reviews" in check["zones"]["JP-27-104"]["verdict"]


# ---------------------------------------------------------------- the other hazards, played through the same watch
BAY_WARD, TOKYO_WARD = "JP-27-104", "JP-13-108"


def played(hazard, monkeypatch):
    """A replay, with a registry of its own: a ward attested is followed from then on."""
    monkeypatch.setenv("WELLBIAN_API_URL", "https://wellbian.test")
    sent, followed = [], {}

    def attest(disaster_id, hazard_name, readings, basis, simulated):
        followed.update({zone: disaster_id for zone in readings["primary"]})
        return recorder(sent)(disaster_id, hazard_name, readings, basis, simulated)

    checks = watch.play_hazard(RULES, hazard, pause=0, attest=attest, running=lambda *a: dict(followed),
                               rise=lambda *a: None)
    return checks, sent


def test_the_tohoku_earthquake_pays_koto_once_the_usgs_has_it_and_never_osaka(monkeypatch):
    checks, sent = played("earthquake", monkeypatch)
    koto, bay = [c["zones"][TOKYO_WARD] for c in checks], [c["zones"][BAY_WARD] for c in checks]
    assert [z["verdict"] for z in koto] == ["no strong earthquake", "intensity reported by the agency, the USGS has no such "
                                             "earthquake: not paid", "earthquake here now"]
    assert [(z["official"], z["measured"]) for z in koto] == [(0.0, 0.0), (5.5, 0.0), (5.5, 5.5)]   # 5 upper, as observed
    assert [(z["official"], z["measured"]) for z in bay] == [(0.0, 0.0), (3.0, 0.0), (3.0, 3.0)]
    assert all(z["verdict"] == "no strong earthquake" for z in bay)
    assert [bool(c["disaster"]) for c in checks] == [False, False, True] and checks[2]["disaster"].startswith("EQ-SIM-")
    assert len(sent) == 1 and sent[0]["hazard"] == "earthquake" and sent[0]["simulated"]
    assert set(sent[0]["readings"]["primary"]) == set(sent[0]["readings"]["confirm"]) == {TOKYO_WARD}
    assert "M9" in koto[2]["bulletin"] and "38.1N 142.9E" in koto[2]["bulletin"]
    assert checks[2]["columns"] == ["Observed by the agency (intensity)", "Confirmed by the USGS (intensity)"]


SYLHET, PARIS = "BD-60-091", "FR-75-104"


def test_the_sylhet_floods_of_2022_pay_on_the_day_the_gauge_passes_the_trigger(monkeypatch):
    monkeypatch.delenv("WELLBIAN_API_KEY", raising=False)
    checks, sent = played("flood", monkeypatch)
    assert all(set(c["zones"]) == {SYLHET} for c in checks)   # the replay reads Sylhet and gives no figure to any other ward
    ward = [c["zones"][SYLHET] for c in checks]
    assert [(z["official"], z["measured"]) for z in ward] == [(67.0, 24), (109.0, 24), (304.0, 24)]   # mm, hours with rain
    assert [z["verdict"] for z in ward] == ["no flood", "no flood", "flood here now"]
    assert [bool(c["disaster"]) for c in checks] == [False, False, True] and checks[2]["disaster"].startswith("FL-SIM-")
    assert len(sent) == 1 and sent[0]["readings"]["primary"] == {SYLHET: 67.2}
    import os
    assert "WELLBIAN_API_KEY" not in os.environ   # the subscriber's token of the replay is taken back


def test_the_paris_heatwave_of_2019_pays_once_the_city_and_the_airport_both_show_it(monkeypatch):
    monkeypatch.delenv("WELLBIAN_API_KEY", raising=False)
    checks, sent = played("heatwave", monkeypatch)
    assert all(set(c["zones"]) == {PARIS} for c in checks)
    ward = [c["zones"][PARIS] for c in checks]
    assert [(z["official"], z["measured"]) for z in ward] == [(24.6, 30.2), (32.2, 33.5), (31.6, 41.0)]   # WBGT estimates
    assert ward[0]["verdict"] == "no heatwave" and ward[1]["verdict"] == "heatwave here now"
    assert "followed by its reviews" in ward[2]["verdict"]
    assert len(sent) == 1 and sent[0]["hazard"] == "heatwave" and set(sent[0]["readings"]["primary"]) == {PARIS}


def test_a_live_reading_never_asks_for_the_wards_of_the_replays():
    assert PARIS not in sources.coverage(RULES) and SYLHET not in sources.coverage(RULES)
    assert {PARIS, SYLHET} <= set(sources.coverage(watch.replay_rules(RULES)))
    assert set(sources.coverage(watch.replay_rules(RULES, ["sylhet"]))) == {SYLHET}
    assert RULES["oracle"]["instruments"]["zones"].keys() == sources.coverage(RULES).keys()   # the rules are not changed


def test_every_replay_tells_the_scene_its_name_and_where_to_look():
    assert set(watch.SCENES) == set(watch.PLAYS)
    assert {told["focus"] for told in watch.SCENES.values()} == {"tokyo", "sylhet", "paris"} and all(t["title"] for t in watch.SCENES.values())
    assert watch.SCENES["earthquake"]["epicentre"] == [142.86, 38.1033]


def test_every_hazard_of_the_rules_can_be_played():
    assert set(watch.PLAYS) | {"typhoon"} == set(RULES["hazards"])
    assert watch.decide({"primary": {"A": 60}, "confirm": {"A": 10}}, {}, "flood")[1]["A"].startswith("a warning and rain")


def test_a_play_takes_as_followed_only_the_disasters_it_started_itself(monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(watch, "running_zones", lambda name, rules: {"JP-27-104": f"TY-SIM-{now - 900}",
                                                                      "JP-27-107": f"TY-SIM-{now + 5}"})
    mine = watch._own_run(None)
    assert mine("typhoon", RULES) == {"JP-27-107": f"TY-SIM-{now + 5}"}   # the earlier play's ward is free again
    assert watch._own_run(NOBODY) is NOBODY


def test_a_play_stops_at_its_next_pause_when_another_is_asked(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_URL", "https://wellbian.test")
    watch.halt()
    try:
        checks = watch.play_hazard(RULES, "earthquake", pause=30, attest=recorder([]), running=NOBODY)
    finally:
        watch.halt(False)
    assert len(checks) == 1


def test_the_last_reading_is_shown_before_the_ledger_answers():
    seen = []

    def attest(disaster_id, *rest):
        seen.append([c["disaster"] for c in watch.checks()][-1] == disaster_id)
        return {"attested": True, "signers": ["a", "b"]}

    checks = watch.play(RULES, pause=0, attest=attest, running=NOBODY)
    assert seen == [True] and checks[-1]["outcome"].startswith("attested by")
    assert sum(c["disaster"] == checks[-1]["disaster"] for c in watch.checks()) == 1

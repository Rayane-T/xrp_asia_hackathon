"""The wellbian client, against answers shaped like the ones its API served on 10 December 2026."""
import httpx
import pytest

from app.oracle import intake, sources
from app.rules import engine as rules_engine
import os

RULES = rules_engine.load_rules(os.environ["RULES_PATH"])
ZONE = "JP-13-108"
NOT_COVERED = "JP-23-111"   # a ward of Nagoya: in the provider's catalogue, not in the rules


def provider(wind=4.2, temp=8.1, humi=82, wind_max=8.7, tmax=15, humidity_mean=89.6, calls=None, status=200,
             verdict="verified"):
    def answer(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append((request.url.path, dict(request.url.params), request.headers))
        if status != 200:
            return httpx.Response(status, json={"error": "no"})
        path = request.url.path
        if path == "/api/v1/index":
            return httpx.Response(200, json={"runId": "run_RUVSx4Esfu", "asOf": "2026-12-10T01:01:02.360Z", "cities": [
                {"city": request.url.params.get("city", "tokyo"), "date": "2026-12-10", "wdi": 43, "tdi": 47.6,
                 "index": {"humi": humi, "precip": 0, "temp": temp, "wind": wind}}]})
        if path == "/api/v1/sub/live":  # as served to a subscription token on 10 December 2026
            return httpx.Response(200, json={
                "covers": {"cities": ["osaka", "tokyo"], "count": 2}, "asOf": "2026-12-10T01:01:02.360Z",
                "subscription": {"city": "tokyo", "from": "2026-12-09", "to": "2027-06-30"},
                "index": {"runId": "run_RUVSx4Esfu", "nSources": 11, "confidence": "high",
                          "values": {"temp": temp, "humi": humi, "wind": wind, "precip": 0}},
                "verdictOracle": {"verdict": verdict, "settlementEligible": verdict == "verified"},
                "todayAccumulated": {"date": "2026-12-10", "precip": 0, "wind": 3.7}})
        if path == "/api/v1/agent/oracle":
            return httpx.Response(200, json={"index": {"humi": humi, "precip": 0, "temp": temp, "wind": wind},
                                             "wdi": 43, "tdi": 47.6, "rain": False, "verdict": "verified",
                                             "credits": {"left": 99}})
        if path in ("/api/v1/station/RJTT", "/api/v1/station/RJBB"):
            return httpx.Response(200, json={"station": {"icao": path[-4:]}, "stationToday": "2026-12-10"})
        if path in ("/api/v1/station/RJTT/2026-12-10", "/api/v1/station/RJBB/2026-12-10"):
            return httpx.Response(200, json={"date": "2026-12-10", "revision": "08850459a5a5aa84", "values": {
                "tmax": tmax, "humidityMean": humidity_mean, "windMean": 6.3, "windMax": wind_max,
                "units": {"temperature": "°C", "wind": "m/s", "humidity": "%"}}})
        return httpx.Response(404, json={"error": "unknown"})
    return httpx.Client(base_url="https://wellbian.test", transport=httpx.MockTransport(answer))


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_URL", "https://wellbian.test")
    monkeypatch.delenv("WELLBIAN_API_KEY", raising=False)


def test_wellbian_is_the_only_provider_and_is_silent_until_configured(monkeypatch):
    assert sources.PROVIDER == "wellbian"
    monkeypatch.delenv("WELLBIAN_API_URL")
    assert not sources.configured()
    with pytest.raises(sources.SourceNotReady, match="not configured"):
        sources.instrument_readings("typhoon", [ZONE], RULES)


def test_it_reads_only_the_hazards_and_zones_the_rules_declare():
    assert sources.measure_of("typhoon", RULES) == "wind" and sources.measure_of("heatwave", RULES) == "wbgt"
    assert sources.measure_of("flood", RULES) == "" and sources.measure_of("meteor", RULES) == ""
    osaka = {"city": "osaka", "station": "RJBB"}
    assert sources.coverage(RULES) == {ZONE: {"city": "tokyo", "station": "RJTT"}, "JP-27-104": osaka,
                                       "JP-27-107": osaka, "JP-27-108": osaka, "JP-27-113": osaka, "JP-27-125": osaka}
    with pytest.raises(sources.SourceNotReady, match="no measure"):
        sources.instrument_readings("flood", [ZONE], RULES, provider())
    with pytest.raises(sources.SourceNotReady, match="covers none"):
        sources.instrument_readings("typhoon", [NOT_COVERED], RULES, provider())


def test_wards_that_share_a_city_are_read_with_one_call_per_city_and_per_station():
    calls = []
    bay = ["JP-27-104", "JP-27-107", "JP-27-108", "JP-27-113", "JP-27-125"]
    readings, basis = sources.instrument_evidence("typhoon", bay + [ZONE], RULES, provider(wind=38, wind_max=47, calls=calls))
    assert set(readings["primary"]) == set(readings["confirm"]) == set(bay + [ZONE])
    assert len({readings["primary"][z] for z in bay}) == 1 and readings["confirm"]["JP-27-125"] == 86.0
    assert basis["primary"]["runs"]["JP-27-125"].startswith("osaka ") and basis["confirm"]["records"][ZONE].startswith("RJTT ")
    assert sorted(path for path, _, _ in calls) == sorted(
        ["/api/v1/index"] * 2 + [f"/api/v1/station/{s}{d}" for s in ("RJBB", "RJTT") for d in ("", "/2026-12-10")])


def test_calm_weather_scores_zero_for_both_roles():
    readings, basis = sources.instrument_evidence("typhoon", [ZONE, NOT_COVERED], RULES, provider())
    assert readings == {"primary": {ZONE: 0.0}, "confirm": {ZONE: 0.0}}  # the zone not covered is left out
    assert basis["primary"]["values"] == {ZONE: 4.2} and basis["confirm"]["values"] == {ZONE: 8.7}
    assert basis["primary"]["runs"][ZONE] == "tokyo run_RUVSx4Esfu 2026-12-10T01:01:02.360Z"
    assert basis["confirm"]["records"][ZONE] == "RJTT 2026-12-10 08850459a5a5aa84"


def test_a_typhoon_is_scored_on_the_scale_of_the_rules_from_two_different_products():
    readings = sources.instrument_readings("typhoon", [ZONE], RULES, provider(wind=33, wind_max=44))
    assert readings == {"primary": {ZONE: 60.0}, "confirm": {ZONE: 80.0}}


def test_heat_is_read_as_a_wbgt_estimate_from_temperature_and_humidity():
    assert sources.wbgt(30, 60) == pytest.approx(30.95, abs=0.1)  # 0.567 x 30 + 0.393 x 25.5 hPa + 3.94
    readings, basis = sources.instrument_evidence("heatwave", [ZONE], RULES,
                                                  provider(temp=30, humi=60, tmax=31, humidity_mean=60))
    assert basis["primary"]["values"][ZONE] == sources.wbgt(30, 60)
    assert 40 < readings["primary"][ZONE] < readings["confirm"][ZONE] < 80


def test_a_value_the_provider_does_not_give_is_an_abstention_not_a_zero():
    readings, basis = sources.instrument_evidence("typhoon", [ZONE], RULES, provider(wind_max=None))
    assert readings == {"primary": {ZONE: 0.0}} and set(basis) == {"primary"}


@pytest.mark.parametrize("key,path,header", [
    ("", "/api/v1/index", None),
    ("wdm_sub_abc", "/api/v1/sub/live", ("authorization", "Bearer wdm_sub_abc")),
    ("wdm_key_abc", "/api/v1/agent/oracle", ("x-api-key", "wdm_key_abc")),
])
def test_the_credential_prefix_picks_the_consensus_endpoint(monkeypatch, key, path, header):
    monkeypatch.setenv("WELLBIAN_API_KEY", key)
    calls = []
    readings, basis = sources.instrument_evidence("typhoon", [ZONE], RULES, provider(wind=33, calls=calls))
    assert readings["primary"] == {ZONE: 60.0} and basis["primary"]["values"] == {ZONE: 33}
    if path != "/api/v1/agent/oracle":  # the metered answer names no run
        assert basis["primary"]["runs"][ZONE] == "tokyo run_RUVSx4Esfu 2026-12-10T01:01:02.360Z"
    first_path, params, headers = calls[0]
    assert first_path == path and params == {"city": "tokyo"}
    if header:
        assert headers[header[0]] == header[1]
    assert all("authorization" not in h and "x-api-key" not in h for _, _, h in calls[1:])  # station records are public


def test_refusals_are_reported_without_the_credential(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "something-else")
    with pytest.raises(sources.SourceNotReady, match="neither"):
        sources.instrument_readings("typhoon", [ZONE], RULES, provider())
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_key_secret")
    for status, word in ((401, "credential"), (402, "payment"), (429, "free tier"), (500, "error")):
        with pytest.raises(sources.SourceNotReady, match=word) as caught:
            sources.instrument_readings("typhoon", [ZONE], RULES, provider(status=status))
        assert "wdm_key_secret" not in str(caught.value)


def test_a_review_weighs_reports_against_the_highest_the_instruments_measured():
    history = [{"informs": {"primary": {ZONE: 60.0}, "confirm": {ZONE: 80.0}}},
               {"informs": {"primary": {ZONE: 70.0}, "confirm": {ZONE: 10.0}, "reports": {ZONE: 99.0}}}]
    assert intake.peak(history, {"primary": {ZONE: 5.0}, "confirm": {ZONE: 0.0}}) == {
        "primary": {ZONE: 70.0}, "confirm": {ZONE: 80.0}}
    assert intake.peak(history[:1], {})["primary"] == {ZONE: 60.0}  # provider silent: what is on record stands


def test_a_consensus_the_provider_does_not_call_verified_is_not_read(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_sub_abc")
    readings = sources.instrument_readings("typhoon", [ZONE], RULES, provider(wind=44, wind_max=44, verdict="mismatch"))
    assert readings == {"confirm": {ZONE: 80.0}}  # one role alone never produces a score

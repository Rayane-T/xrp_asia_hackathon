"""The wellbian client, against answers shaped like the ones its API served on 10 December 2026,
and the two signals of a typhoon: the official bulletin and the wind measured now."""
import httpx
import pytest

from datetime import datetime, timezone

from app.oracle import fusion, intake, official, sources
from app.rules import engine as rules_engine
import os

RULES = rules_engine.load_rules(os.environ["RULES_PATH"])
ZONE = "JP-13-108"
NOT_COVERED = "JP-23-111"   # a ward of Nagoya: in the provider's catalogue, not in the rules
BAY = ["JP-27-104", "JP-27-107", "JP-27-108", "JP-27-113", "JP-27-125"]
NOW = datetime(2026, 12, 10, 1, 11, 2, tzinfo=timezone.utc).timestamp()   # ten minutes after the consensus below


def warnings_file(prefecture, kinds):
    """A prefecture's warnings as the JMA served them on 11 December 2026 (Osaka, cut down to three
    municipalities, and Koto in Tokyo), with the heavy rain product's kinds replaced by `kinds`."""
    areas = {"270000": ["2710000", "2714000", "2720200"], "130000": ["1310800"]}[prefecture]
    nothing = [{"status": "発表警報・注意報はなし"}]
    return [
        {"controlDatetime": "2026-11-15T04:29:48Z", "reportDatetime": "2026-11-15T13:29:00+09:00", "infoType": "発表",
         "publishingOffice": "大阪管区気象台", "headlineText": "注意報を解除します。", "dataTypeCode": "VPWW55",
         "warning": {"class10Items": [{"areaCode": prefecture, "kinds": kinds}],
                     "class20Items": [{"areaCode": area, "kinds": kinds} for area in areas]}},
        {"controlDatetime": "2026-12-06T02:49:10Z", "reportDatetime": "2026-12-06T11:49:00+09:00", "infoType": "発表",
         "publishingOffice": "大阪管区気象台", "headlineText": "注意報を解除します。", "dataTypeCode": "VPWW58",
         "warning": {"class10Items": [{"areaCode": prefecture, "kinds": [{"code": "15", "status": "解除"}]}],
                     "class20Items": [{"areaCode": area, "kinds": nothing} for area in areas]}}]


RAIN_KINDS = {"warning": [{"code": "03", "status": "継続"}], "special": [{"code": "33", "status": "発表"}],
              "advisory": [{"code": "10", "status": "発表"}], "lifted": [{"code": "10", "status": "解除"}],   # lifted: as served
              "lifted warning": [{"code": "03", "status": "解除"}], "none": [{"status": "発表警報・注意報はなし"}],
              "unknown": [{"code": "47", "status": "発表"}]}


def agency(lat=34.2, lon=135.2, minutes_old=20, max_wind=45, storm_km=150, gale_km=400, active=True, status=200,
           calls=None, rain="warning"):
    """Answers in the shape app/oracle/official.py expects of the JMA. That shape is assumed:
    no cyclone was active on 10 December 2026, so no real specifications file could be read."""
    issued = datetime.fromtimestamp(NOW - minutes_old * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def answer(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        if status != 200:
            return httpx.Response(status, text="no")
        if request.url.path in ("/bosai/warning/data/r8/270000.json", "/bosai/warning/data/r8/130000.json"):
            return httpx.Response(200, json=warnings_file(request.url.path[-11:-5], RAIN_KINDS[rain]))
        if request.url.path == "/bosai/typhoon/data/targetTc.json":
            return httpx.Response(200, json=[{"tropicalCyclone": "TC2621"}] if active else [])
        if request.url.path == "/bosai/typhoon/data/TC2621/specifications.json":
            return httpx.Response(200, json=[
                {"name": {"jp": "台風第21号", "en": "TEST"}},
                {"part": {"jp": "実況", "en": "Analysis"}, "validtime": {"JST": "ignored", "UTC": issued},
                 "position": {"deg": [lat, lon]}, "maximumWind": {"sustained": {"kt": "85", "m/s": str(max_wind)}},
                 "stormWarning": [{"range": {"km": str(storm_km), "nm": "80"}}],
                 "galeWarning": [{"area": "SE", "range": {"km": str(gale_km + 150)}}, {"area": "NW", "range": {"km": str(gale_km)}}]},
                {"part": {"en": "Forecast 12h"}, "position": {"deg": [36.0, 137.0]}}])
        return httpx.Response(404, text="unknown")
    return httpx.Client(base_url="https://jma.test", transport=httpx.MockTransport(answer))


def read(hazard, zones, wellbian, bulletin=None, now=NOW):
    return sources.evidence(hazard, zones, RULES, wellbian, bulletin if bulletin is not None else agency(active=False), now)


def provider(wind=4.2, temp=8.1, humi=82, wind_max=8.7, tmax=15, humidity_mean=89.6, calls=None, status=200,
             verdict="verified", rain_today=0, rain_reports=0, rain_before=0, rain_verdict="single_source",
             history=200):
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
                "verdictOracle": {"verdict": verdict, "settlementEligible": verdict == "verified",
                                  "byMetricVerdict": {"temp": "verified", "wind": "verified", "rain": rain_verdict}},
                "todayAccumulated": {"date": "2026-12-10", "precip": rain_today, "wind": 3.7}})
        if path == "/api/v1/sub/history":  # as served on 11 December 2026: `to` stops at the day before today
            if history != 200:
                return httpx.Response(history, json={"error": "no"})
            return httpx.Response(200, json={"from": "2026-12-09", "to": "2026-12-09", "timezone": "Asia/Tokyo", "rows": [
                {"date": "2026-12-09", "hours": 24, "precipSum": rain_before, "windMax": 6.8, "nPoints": 24}]})
        if path == "/api/v1/agent/oracle":
            return httpx.Response(200, json={"index": {"humi": humi, "precip": 0, "temp": temp, "wind": wind},
                                             "wdi": 43, "tdi": 47.6, "rain": False, "verdict": "verified",
                                             "credits": {"left": 99}})
        if path in ("/api/v1/station/RJTT", "/api/v1/station/RJBB"):
            return httpx.Response(200, json={"station": {"icao": path[-4:]}, "stationToday": "2026-12-10"})
        if path[:-10] in ("/api/v1/station/RJTT/", "/api/v1/station/RJBB/") and path[-10:] in ("2026-12-09", "2026-12-10"):
            return httpx.Response(200, json={"date": path[-10:], "revision": "08850459a5a5aa84", "values": {
                "tmax": tmax, "humidityMean": humidity_mean, "windMean": 6.3, "windMax": wind_max,
                "precipObservedCount": rain_reports, "nObservations": 30,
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
    assert sources.measure_of("flood", RULES) == "rain" and sources.measure_of("meteor", RULES) == ""
    assert sources.needs_official("typhoon", RULES) and not sources.needs_official("heatwave", RULES)
    osaka = {"city": "osaka", "station": "RJBB"}
    assert sources.coverage(RULES) == {ZONE: {"city": "tokyo", "station": "RJTT"}, **{z: osaka for z in BAY}}
    assert all(sources.position(z, RULES) for z in BAY + [ZONE]) and sources.position(NOT_COVERED, RULES) is None
    with pytest.raises(sources.SourceNotReady, match="no measure"):
        sources.instrument_readings("meteor", [ZONE], {**RULES, "hazards": {**RULES["hazards"], "meteor": {}}}, provider())
    with pytest.raises(sources.SourceNotReady, match="covers none"):
        sources.instrument_readings("typhoon", [NOT_COVERED], RULES, provider())


# ---------------------------------------------------------------- the rain of the day (flood)
def test_a_flood_is_read_as_the_rain_of_the_day_confirmed_by_the_station(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_sub_abc")
    calls = []
    out = read("flood", BAY, provider(rain_today=325, rain_reports=21, rain_verdict="verified", calls=calls))
    readings, basis = out["readings"], out["basis"]
    assert readings["primary"] == readings["confirm"] == {z: 70.0 for z in BAY}   # 325 mm: halfway between 250 (60) and 400 (80)
    assert basis["primary"]["measure"] == "rain" and basis["primary"]["values"] == {z: 325.0 for z in BAY}
    assert basis["confirm"]["reports"] == {z: 21 for z in BAY}
    assert basis["confirm"]["records"][BAY[0]] == "RJBB 2026-12-10 08850459a5a5aa84"
    assert out["detail"][BAY[0]] == {"consensus": 325.0, "station": 325.0, "reports": 21,
                                     "warning": "heavy rain: warning (VPWW55 of 2026-11-15T13:29:00+09:00)"} and out["notes"] == []
    # one consensus and one station record for the five wards, the record of the day the consensus added up
    assert [path for path, _, _ in calls] == ["/api/v1/sub/live", "/api/v1/sub/history", "/api/v1/station/RJBB/2026-12-10"]
    assert calls[1][1] == {"city": "osaka", "from": "2026-12-09", "to": "2026-12-09", "tz": "station"}
    assert basis["primary"]["runs"][BAY[0]] == "osaka run_RUVSx4Esfu 2026-12-10T01:01:02.360Z, rain of 2026-12-10"


def test_a_storm_of_the_day_before_is_still_read_the_morning_after(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_sub_abc")
    out = read("flood", [ZONE], provider(rain_today=12, rain_before=325, rain_reports=21, rain_verdict="verified"))
    assert out["readings"] == {"primary": {ZONE: 70.0}, "confirm": {ZONE: 70.0}}   # the wetter day, never the sum
    assert out["basis"]["confirm"]["records"][ZONE] == "RJTT 2026-12-09 08850459a5a5aa84"   # the station's record of that day
    assert out["basis"]["primary"]["runs"][ZONE].endswith("rain of 2026-12-09")
    # a dry today needs no voucher: the day before is read whatever the verdict on today's rain
    dry_today = read("flood", [ZONE], provider(rain_before=325, rain_reports=21))
    assert dry_today["readings"]["primary"] == {ZONE: 70.0}
    # the history does not answer: the day in progress is read alone, and the note says so
    alone = read("flood", [ZONE], provider(rain_today=325, rain_before=600, rain_reports=21, rain_verdict="verified", history=402))
    assert alone["readings"]["primary"] == {ZONE: 70.0} and "day before 2026-12-10 could not be read" in alone["notes"][0]


def test_a_station_that_saw_no_rain_contradicts_the_consensus(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_sub_abc")
    out = read("flood", [ZONE], provider(rain_today=325, rain_reports=1, rain_verdict="verified"))
    assert out["readings"] == {"primary": {ZONE: 70.0}, "confirm": {ZONE: 0.0}}   # too far apart to be fused: no payout
    assert out["basis"]["confirm"]["values"] == {ZONE: 0.0} and out["basis"]["confirm"]["reports"] == {ZONE: 1}
    assert out["notes"] == ["station RJTT saw precipitation in 1 of its reports on 2026-12-10: it does not confirm "
                            "the rain of tokyo"]
    dry = read("flood", [ZONE], provider())["readings"]
    assert dry == {"primary": {ZONE: 0.0}, "confirm": {ZONE: 0.0}}   # a dry day is a reading, not an abstention


def test_rain_the_provider_does_not_vouch_for_is_an_abstention(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_sub_abc")
    for doubt in ({"verdict": "mixed", "rain_verdict": "verified"}, {"rain_verdict": "single_source"}):
        calls = []
        out = read("flood", [ZONE], provider(rain_today=325, rain_before=600, rain_reports=21, calls=calls, **doubt))
        assert out["readings"] == {} and out["detail"][ZONE] == {"reports": 21}   # the station has no amount of its own
        assert out["notes"] == ["wellbian has no verified consensus for tokyo"]
        assert "/api/v1/sub/history" not in [path for path, _, _ in calls]
    stale = read("flood", [ZONE], provider(rain_today=325, rain_reports=21, rain_verdict="verified"), now=NOW + 3600)
    assert stale["readings"] == {} and "not read" in stale["notes"][0]


@pytest.mark.parametrize("key", ["", "wdm_key_abc"])
def test_the_rain_of_the_day_is_read_only_with_a_subscription_token(monkeypatch, key):
    monkeypatch.setenv("WELLBIAN_API_KEY", key)
    calls = []
    with pytest.raises(sources.SourceNotReady, match="subscription token"):
        read("flood", [ZONE], provider(rain_today=325, rain_reports=21, calls=calls))
    assert calls == []   # the free consensus is not asked: its answers may not be added up


# ---------------------------------------------------------------- wellbian's two products (heatwave)
def test_heat_is_read_as_a_wbgt_estimate_from_two_different_products():
    assert sources.wbgt(30, 60) == pytest.approx(30.95, abs=0.1)  # 0.567 x 30 + 0.393 x 25.5 hPa + 3.94
    out = read("heatwave", [ZONE, NOT_COVERED], provider(temp=30, humi=60, tmax=31, humidity_mean=60))
    readings, basis = out["readings"], out["basis"]
    assert set(readings["primary"]) == set(readings["confirm"]) == {ZONE}  # the zone not covered is left out
    assert basis["primary"]["values"][ZONE] == sources.wbgt(30, 60)
    assert 40 < readings["primary"][ZONE] < readings["confirm"][ZONE] < 80
    assert basis["primary"]["runs"][ZONE] == "tokyo run_RUVSx4Esfu 2026-12-10T01:01:02.360Z"
    assert basis["confirm"]["records"][ZONE] == "RJTT 2026-12-10 08850459a5a5aa84"


def test_a_value_the_provider_does_not_give_is_an_abstention_not_a_zero():
    out = read("heatwave", [ZONE], provider(tmax=None))
    assert set(out["readings"]) == set(out["basis"]) == {"primary"}
    assert out["notes"] == ["station RJTT has no record for today"]


@pytest.mark.parametrize("key,path,header", [
    ("", "/api/v1/index", None),
    ("wdm_sub_abc", "/api/v1/sub/live", ("authorization", "Bearer wdm_sub_abc")),
    ("wdm_key_abc", "/api/v1/agent/oracle", ("x-api-key", "wdm_key_abc")),
])
def test_the_credential_prefix_picks_the_consensus_endpoint(monkeypatch, key, path, header):
    monkeypatch.setenv("WELLBIAN_API_KEY", key)
    calls = []
    out = read("heatwave", [ZONE], provider(temp=30, humi=60, calls=calls))
    assert out["basis"]["primary"]["values"] == {ZONE: sources.wbgt(30, 60)}
    if path != "/api/v1/agent/oracle":  # the metered answer names no run
        assert out["basis"]["primary"]["runs"][ZONE] == "tokyo run_RUVSx4Esfu 2026-12-10T01:01:02.360Z"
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
    out = read("heatwave", [ZONE], provider(temp=34, humi=70, tmax=34, humidity_mean=70, verdict="mismatch"))
    assert set(out["readings"]) == {"confirm"}  # one role alone never produces a score
    assert out["notes"] == ["wellbian has no verified consensus for tokyo"]


def test_a_consensus_that_is_too_old_is_not_read():
    out = read("heatwave", [ZONE], provider(temp=34, humi=70, tmax=34, humidity_mean=70), now=NOW + 3600)
    assert set(out["readings"]) == {"confirm"} and "70 minutes old" in out["notes"][0]


# ---------------------------------------------------------------- the two signals of a typhoon
def test_the_bulletin_gives_a_ward_the_wind_of_the_area_it_is_in():
    b = official.Bulletin("jma", "TC2621", "TEST", int(NOW), 34.0, 135.0, 45.0, 150.0, 400.0)
    at = lambda km: (34.0 + km / 111.195, 135.0)          # a point this far north of the centre
    assert official.distance_km(34.0, 135.0, *at(100)) == pytest.approx(100, abs=0.5)
    assert official.local_wind(b, *at(0)) == 45.0 and official.local_wind(b, *at(75)) == pytest.approx(35.0, abs=0.1)
    assert official.local_wind(b, *at(149)) >= 25.0 > official.local_wind(b, *at(151)) > 15.0   # edge of the storm area
    assert official.local_wind(b, *at(399)) >= 15.0 and official.local_wind(b, *at(401)) == 0.0  # edge of the gale area
    assert RULES["hazards"]["typhoon"]["scale"][1] == [25, 40]  # the storm area's 25 m/s is the trigger, by the rules


def test_the_agency_is_read_through_its_adapter_and_an_unreadable_bulletin_is_refused():
    calls = []
    [b] = official.jma(agency(calls=calls))
    assert (b.source, b.storm_id, b.name, b.lat, b.lon, b.max_wind) == ("jma", "TC2621", "TEST", 34.2, 135.2, 45.0)
    assert b.storm_radius_km == 150 and b.gale_radius_km == 400 and b.issued_at == int(NOW - 1200)  # the narrow side
    assert calls == ["/bosai/typhoon/data/targetTc.json", "/bosai/typhoon/data/TC2621/specifications.json"]
    assert official.jma(agency(active=False)) == []
    with pytest.raises(official.OfficialNotReady, match="HTTP 503"):
        official.jma(agency(status=503))
    broken = httpx.Client(base_url="https://jma.test", transport=httpx.MockTransport(lambda r: httpx.Response(
        200, json=[{"tropicalCyclone": "TC2621"}] if r.url.path.endswith("targetTc.json") else [{"part": {"en": "Analysis"}}])))
    with pytest.raises(official.OfficialNotReady, match="could not be read"):
        official.jma(broken)
    assert official.config(RULES) == {"JP": {"source": "jma", "max_age_minutes": 200, "asymmetric": "mean"}} and official.country_of(ZONE) == "JP"
    with pytest.raises(official.OfficialNotReady, match="no official source"):
        official.read("PH", RULES, agency(), NOW)


def test_a_typhoon_on_the_bay_with_the_wind_measured_there_reads_on_both_signals():
    calls, asked = [], []
    out = read("typhoon", BAY + [ZONE], provider(wind=38, wind_max=47, calls=calls), agency(calls=asked))
    readings, basis = out["readings"], out["basis"]
    assert set(readings["primary"]) == set(readings["confirm"]) == set(BAY + [ZONE])
    assert all(readings["primary"][z] >= 40 and readings["confirm"][z] == 69.1 for z in BAY)  # 38 m/s, the lower of 38 and 47
    assert readings["primary"][ZONE] < 40   # Tokyo is outside the storm area: no payment there, whatever the wind
    assert basis["confirm"]["consensus"]["JP-27-125"] == 38 and basis["confirm"]["station"]["JP-27-125"] == 47
    assert basis["confirm"]["runs"]["JP-27-125"].startswith("osaka ") and basis["confirm"]["records"][ZONE].startswith("RJTT ")
    assert "jma TC2621 TEST, analysis of 2026-12-10T00:51Z" in basis["primary"]["bulletins"]["JP-27-104"]
    assert basis["primary"]["sources"] == {"JP": "jma"} and basis["primary"]["read_at"] == "2026-12-10T01:11:02Z"
    assert out["notes"] == [] and out["detail"]["JP-27-104"]["measured"] == 38
    # one call per city and per station, and one reading of the agency, however many wards
    assert sorted(path for path, _, _ in calls) == sorted(
        ["/api/v1/index"] * 2 + [f"/api/v1/station/{s}{d}" for s in ("RJBB", "RJTT") for d in ("", "/2026-12-10")])
    assert len(asked) == 2


def test_no_active_typhoon_reads_as_zero_and_calm_wind_reads_as_zero():
    out = read("typhoon", [ZONE], provider())
    assert out["readings"] == {"primary": {ZONE: 0.0}, "confirm": {ZONE: 0.0}}
    assert out["basis"]["primary"]["bulletins"] == {ZONE: "no active typhoon"}
    assert out["basis"]["confirm"]["values"] == {ZONE: 4.2}


def test_wind_without_a_bulletin_and_a_bulletin_without_wind_are_each_one_signal_only():
    gale = read("typhoon", BAY, provider(wind=38, wind_max=47))["readings"]
    assert all(v == 0.0 for v in gale["primary"].values()) and all(v > 40 for v in gale["confirm"].values())
    early = read("typhoon", BAY, provider(wind=9, wind_max=12), agency())["readings"]
    assert all(v >= 40 for v in early["primary"].values()) and all(v == 0.0 for v in early["confirm"].values())


def test_the_wind_measured_now_is_held_down_to_what_the_station_recorded():
    out = read("typhoon", BAY, provider(wind=40, wind_max=20), agency())
    assert out["basis"]["confirm"]["values"]["JP-27-104"] == 20 and out["readings"]["confirm"]["JP-27-104"] < 40


def test_a_stale_bulletin_a_silent_agency_and_a_stale_consensus_are_abstentions():
    old = read("typhoon", BAY, provider(wind=38, wind_max=47), agency(minutes_old=300))
    assert set(old["readings"]) == {"confirm"} and "300 minutes old" in old["notes"][0]
    down = read("typhoon", BAY, provider(wind=38, wind_max=47), agency(status=503))
    assert set(down["readings"]) == {"confirm"} and down["notes"] == ["official source for JP: the agency answered HTTP 503 on /bosai/typhoon/data/targetTc.json"]
    late = read("typhoon", BAY, provider(wind=38, wind_max=47), agency(minutes_old=80), now=NOW + 3600)
    assert set(late["readings"]) == {"primary"} and "70 minutes old" in late["notes"][0]


def test_a_consensus_with_no_time_cannot_stand_for_now(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_key_abc")   # the metered answer of the mock carries no asOf
    out = read("typhoon", BAY, provider(wind=38, wind_max=47), agency())
    assert set(out["readings"]) == {"primary"} and "carries no time" in out["notes"][0]


def test_the_current_state_is_the_block_the_agency_marks_with_zero_advanced_hours():
    """The shape the agency's own typhoon page reads (checked in its code on 10 December 2026):
    a title block, then blocks told apart by advancedHours, with the time under validtime.JST."""
    block = lambda hours, lat, when: {
        "part": "forecast" if hours else "analysis", "advancedHours": hours, "validtime": {"JST": when},
        "position": {"deg": [lat, 135.2]}, "maximumWind": {"sustained": {"kt": 85, "m/s": 45}},
        "stormWarning": [{"range": {"km": 190}}, {"range": {"km": 110}}], "galeWarning": [{"range": {"km": 440}}]}
    parts = [{"part": "title", "name": {"jp": "台風第21号", "en": "TEST"}},
             block(1, 34.5, "2026-12-10T11:00:00+09:00"),     # the one-hour estimate comes first
             block(0, 34.2, "2026-12-10T10:00:00"),           # the analysis, its time with no offset
             block(24, 38.0, "2026-12-11T09:00:00+09:00")]
    b = official._jma_bulletin("TC2621", parts)
    assert (b.name, b.lat, b.max_wind, b.storm_radius_km, b.gale_radius_km) == ("TEST", 34.2, 45.0, 110, 440)
    assert b.issued_at == int(datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc).timestamp())   # 10:00 in Japan
    assert official._jma_bulletin("TC2621", [parts[0], parts[1], parts[3]]) is None   # forecasts only: no current state
    assert official._time("2026-12-10T10:00:00") is None                              # no zone and no key: not read


def test_a_past_typhoon_is_read_from_the_agency_track_as_it_was_known_at_the_time():
    from app.oracle import besttrack
    track, reports = besttrack.jebi()
    assert len(track) == 13 and reports[0][1] == 5.7 and reports[-1] == (1536035400, 41.2, 50.9)
    landfall = next(b for b in track if b.issued_at == 1536033600)       # 4 September 2018, 04:00 UTC
    assert (landfall.storm_id, landfall.name, landfall.lat, landfall.lon, landfall.max_wind) == ("1821", "JEBI", 34.3, 134.8, 43.7)
    assert (landfall.storm_radius_km, landfall.storm_wide_km, landfall.gale_radius_km, landfall.gale_wide_km) == (74.1, 185.2, 222.2, 555.6)
    known = besttrack.feed(track)
    assert known(1536033600 + 899) == [landfall] and known(track[0].issued_at - 1) == []   # never a later analysis
    # a cyclone that is not round: the rules choose between its short side and the mean of its two sides
    assert landfall.radii("narrow") == (74.1, 222.2) and landfall.radii("mean") == pytest.approx((129.65, 388.9))
    at = (34.65, 135.46)                                                 # Osaka Bay, about 72 km from that centre
    assert official.local_wind(landfall, *at, "mean") > 30 > official.local_wind(landfall, *at, "narrow") >= 25
    far = (34.3, 136.2)                                                  # about 129 km east: inside the mean radius only
    assert official.local_wind(landfall, *far, "mean") >= 25 > official.local_wind(landfall, *far, "narrow")


# ---------------------------------------------------------------- the flood's gate: the agency's heavy rain warning
WET = dict(rain_today=325, rain_reports=21, rain_verdict="verified")


def flood(zones, rain, **agency_args):
    return read("flood", zones, provider(**WET), agency(active=False, rain=rain, **agency_args))


def test_the_rain_pays_only_where_the_agency_has_a_heavy_rain_warning_in_force(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_sub_test")
    for rain in ("warning", "special"):
        out = flood([ZONE], rain)
        assert out["readings"]["primary"][ZONE] == out["readings"]["confirm"][ZONE] >= fusion.TRIGGER
        assert rain in out["basis"]["primary"]["warnings"][ZONE] and "VPWW55 of 2026-11-15T13:29:00+09:00" in out["detail"][ZONE]["warning"]
    for rain in ("advisory", "lifted", "lifted warning", "none"):
        out = flood([ZONE], rain)
        assert out["readings"]["primary"] == {ZONE: 0} and out["readings"]["confirm"][ZONE] >= fusion.TRIGGER, rain
        assert out["basis"]["primary"]["values"] == {ZONE: 325}   # the rain is still on the record
        assert fusion.zone_scores(out["readings"], RULES["hazards"]["flood"]["weights"]) == {}, rain


def test_the_wards_of_osaka_share_one_warning_and_one_call(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_sub_test")
    calls = []
    out = flood(BAY + [ZONE], "warning", calls=calls)
    assert sorted(calls) == ["/bosai/warning/data/r8/130000.json", "/bosai/warning/data/r8/270000.json"]
    assert set(out["basis"]["primary"]["warnings"]) == set(BAY + [ZONE])
    assert "heavy rain warning is in force" in out["basis"]["primary"]["product"]


def test_a_warning_code_that_is_not_known_pays_nothing_and_says_so(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_sub_test")
    out = flood([ZONE], "unknown")
    assert out["readings"]["primary"] == {ZONE: 0}
    assert "code 47 of the heavy rain product is not known" in out["basis"]["primary"]["warnings"][ZONE]


def test_an_agency_that_does_not_answer_is_an_abstention_for_the_flood(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_sub_test")
    out = flood([ZONE], "warning", status=503)
    assert "primary" not in out["readings"] and out["readings"]["confirm"][ZONE] >= fusion.TRIGGER
    assert any("heavy rain warnings" in text for text in out["notes"])


def test_a_zone_with_no_warning_source_is_read_from_the_rain_alone(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_KEY", "wdm_sub_test")
    rules = {**RULES, "oracle": {k: v for k, v in RULES["oracle"].items() if k != "warnings"}}
    out = sources.evidence("flood", [ZONE], rules, provider(**WET), agency(active=False, status=503), NOW)
    assert out["readings"]["primary"][ZONE] >= fusion.TRIGGER and "warnings" not in out["basis"]["primary"]


def test_the_warnings_are_read_per_municipality():
    levels = official.rain_warnings(["2710000", "1310800", "2799900", "bad"], agency(active=False, rain="lifted"))
    assert levels == {"2710000": ("none", "heavy rain: none"), "1310800": ("none", "heavy rain: none")}
    with pytest.raises(official.OfficialNotReady):
        official.rain_warnings(["2710000"], httpx.Client(base_url="https://jma.test", transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"not": "a list"}))))

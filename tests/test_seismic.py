"""The earthquake's two agencies, against the answers they served on 11 December 2026 for the
earthquake of 19 November 2026 in Kumamoto: the JMA's report of hypocentre and intensity (cut
down to eight municipalities) and the USGS's catalogue entry for the same earthquake."""
import copy
import os
from datetime import datetime, timezone

import httpx
import pytest

from app.oracle import fusion, seismic, sources
from app.rules import engine as rules_engine

RULES = rules_engine.load_rules(os.environ["RULES_PATH"])
NOW = datetime(2026, 11, 18, 18, 0, tzinfo=timezone.utc).timestamp()   # 38 minutes after the earthquake
AMAKUSA, YATSUSHIRO, KOTO = "JP-43-513", "JP-43-203", "JP-13-108"       # 5 lower, 4, and a ward of Tokyo that felt nothing

JMA_REPORT = {
    "ctt": "20261119022646", "eid": "20261119022225", "rdt": "2026-11-19T02:26:00+09:00", "ttl": "震源・震度情報",
    "ift": "発表", "ser": "1", "at": "2026-11-19T02:22:00+09:00", "anm": "熊本県天草・芦北地方", "acd": "743",
    "cod": "+32.3+130.4-10000/", "mag": "5.7", "maxi": "5-", "json": "20261119022646_20261119022225_VXSE5k_1.json",
    "int": [{"code": "43", "maxi": "5-", "city": [
        {"code": "4351300", "maxi": "5-"}, {"code": "4351400", "maxi": "5-"}, {"code": "4320300", "maxi": "4"},
        {"code": "4350100", "maxi": "4"}, {"code": "4350500", "maxi": "4"}, {"code": "4351200", "maxi": "4"},
        {"code": "4350600", "maxi": "3"}, {"code": "4351000", "maxi": "3"}]}]}
JMA_OTHER_KINDS = [   # the same earthquake's other reports, as listed: none carries an intensity per municipality
    {"ctt": "20261119042524", "eid": "20261119022225", "ttl": "顕著な地震の震源要素更新のお知らせ", "ser": 0,
     "at": "2026-11-19T02:22:00+09:00", "cod": "+3218.4+13026.5-10000/", "mag": "5.7", "maxi": "", "int": []},
    {"ctt": "20261119022455", "eid": "20261119022225", "ttl": "震度速報", "ser": 0, "at": "2026-11-19T02:22:00+09:00",
     "anm": "", "cod": "", "mag": "", "maxi": "5-", "int": [{"code": "43", "maxi": "5-", "city": []}]}]
USGS_FEATURE = {
    "type": "Feature", "id": "us7000tz1n",
    "properties": {"mag": 5.3, "place": "7 km NNW of Tsunagi, Japan", "time": 1795022543507, "status": "reviewed",
                   "magType": "mww", "type": "earthquake", "title": "M 5.3 - 7 km NNW of Tsunagi, Japan"},
    "geometry": {"type": "Point", "coordinates": [130.46, 32.302, 10]}}


def report(**changes):
    """The agency's report, with some municipalities' classes changed: {'4351300': '6-'}."""
    out = copy.deepcopy(JMA_REPORT)
    for city in out["int"][0]["city"]:
        city["maxi"] = changes.get(city["code"], city["maxi"])
    return out


def agency(reports=None, status=200):
    listed = JMA_OTHER_KINDS + ([JMA_REPORT] if reports is None else reports)

    def answer(request: httpx.Request) -> httpx.Response:
        if status != 200 or request.url.path != "/bosai/quake/data/list.json":
            return httpx.Response(status if status != 200 else 404, text="no")
        return httpx.Response(200, json=listed)
    return httpx.Client(base_url="https://jma.test", transport=httpx.MockTransport(answer))


def catalogue(features=None, status=200, calls=None):
    """The USGS: it serves its earthquake only to a question that covers its time and place."""
    features = [USGS_FEATURE] if features is None else features

    def answer(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if calls is not None:
            calls.append(params)
        if status != 200:
            return httpx.Response(status, text="no")
        stamp = lambda text: datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()
        inside = [f for f in features
                  if stamp(params["starttime"]) <= f["properties"]["time"] / 1000 <= stamp(params["endtime"])
                  and f["properties"]["mag"] >= float(params["minmagnitude"])
                  and seismic.distance_km(float(params["latitude"]), float(params["longitude"]),
                                          f["geometry"]["coordinates"][1], f["geometry"]["coordinates"][0]) <= float(params["maxradiuskm"])]
        return httpx.Response(200, json={"type": "FeatureCollection", "metadata": {"count": len(inside)}, "features": inside})
    return httpx.Client(base_url="https://usgs.test", transport=httpx.MockTransport(answer))


def read(zones, jma=None, usgs=None, now=NOW):
    return sources.evidence("earthquake", zones, RULES, jma or agency(), usgs or catalogue(), now)


def test_the_earthquake_is_a_hazard_of_the_rules_read_without_wellbian(monkeypatch):
    monkeypatch.delenv("WELLBIAN_API_URL", raising=False)
    assert sources.measure_of("earthquake", RULES) == "shindo" and not sources.needs_official("earthquake", RULES)
    assert read([AMAKUSA])["readings"]   # no SourceNotReady: wellbian is not asked
    assert seismic.city_code("JP-27-104", RULES) == "2710400" and seismic.city_code("KR-11-140", RULES) == ""


def test_the_scale_pays_from_intensity_5_upper():
    score = lambda value: fusion.measure_subscore("earthquake", value, RULES)
    assert score(5.0) < fusion.TRIGGER <= score(5.5)
    assert [score(v) for v in (3, 4, 5, 5.5, 6, 6.5, 7)] == [0, 10, 30, 45, 65, 85, 100]


def test_the_real_reports_are_read_and_only_the_one_with_municipalities_counts():
    quakes = seismic.jma(agency())
    assert len(quakes) == 1
    quake = quakes[0]
    assert (quake.event_id, quake.lat, quake.lon, quake.magnitude) == ("20261119022225", 32.3, 130.4, 5.7)
    assert quake.at == int(datetime(2026, 11, 18, 17, 22, tzinfo=timezone.utc).timestamp())
    assert quake.cities["4351300"] == 5.0 and quake.cities["4320300"] == 4.0 and len(quake.cities) == 8


def test_the_real_earthquake_is_confirmed_by_the_usgs_and_pays_nothing():
    """Intensity 5 lower, confirmed by the second agency: a real earthquake, under the trigger."""
    out = read([AMAKUSA, YATSUSHIRO])
    assert out["basis"]["primary"]["values"] == {AMAKUSA: 5.0, YATSUSHIRO: 4.0}
    assert out["basis"]["confirm"]["values"] == {AMAKUSA: 5.0, YATSUSHIRO: 4.0}
    assert out["readings"] == {"primary": {AMAKUSA: 30, YATSUSHIRO: 10}, "confirm": {AMAKUSA: 30, YATSUSHIRO: 10}}
    assert "jma 20261119022225 M5.7 of 2026-11-18T17:22Z" in out["basis"]["primary"]["events"][AMAKUSA]
    said = out["basis"]["confirm"]["events"][AMAKUSA]
    assert "usgs us7000tz1n M5.3" in said and "6 km and 23 s from the agency's" in said
    assert all(score < fusion.TRIGGER for values in out["readings"].values() for score in values.values())
    assert not out["notes"]


def test_a_stronger_intensity_reaches_the_tiers_and_the_two_agents_agree():
    out = read([AMAKUSA, YATSUSHIRO], agency([report(**{"4351300": "6-", "4320300": "5+"})]))
    assert out["readings"]["primary"] == {AMAKUSA: 65, YATSUSHIRO: 45} == out["readings"]["confirm"]
    scores = fusion.zone_scores(out["readings"], RULES["hazards"]["earthquake"]["weights"])
    assert scores == {AMAKUSA: 65, YATSUSHIRO: 45}


def test_one_call_to_the_usgs_per_earthquake_however_many_wards():
    calls = []
    read([AMAKUSA, YATSUSHIRO], usgs=catalogue(calls=calls))
    assert len(calls) == 1
    assert calls[0]["starttime"] == "2026-11-18T17:20:00" and calls[0]["endtime"] == "2026-11-18T17:24:00"
    assert (calls[0]["latitude"], calls[0]["longitude"], calls[0]["maxradiuskm"], calls[0]["minmagnitude"]) == (
        "32.300", "130.400", "100", "4.5")


def test_an_earthquake_only_one_agency_reports_stops_the_payout():
    """A forged or broken feed of the agency: intensity 6 upper that the USGS never recorded."""
    out = read([AMAKUSA], agency([report(**{"4351300": "6+"})]), catalogue(features=[]))
    assert out["readings"] == {"primary": {AMAKUSA: 85}, "confirm": {AMAKUSA: 0}}
    assert fusion.zone_scores(out["readings"], RULES["hazards"]["earthquake"]["weights"]) == {}   # too far apart: no score
    assert any("does not confirm" in text for text in out["notes"])


def test_the_usgs_earthquake_must_be_the_same_one():
    elsewhere = copy.deepcopy(USGS_FEATURE)
    elsewhere["geometry"]["coordinates"] = [141.0, 38.0, 30]   # the same minute, off Miyagi
    later = copy.deepcopy(USGS_FEATURE)
    later["properties"]["time"] += 10 * 60 * 1000
    for other in (elsewhere, later):
        out = read([AMAKUSA], usgs=catalogue(features=[other]))
        assert out["readings"]["confirm"] == {AMAKUSA: 0}


def test_a_ward_that_felt_nothing_reads_zero_from_both():
    out = read([KOTO])
    assert out["readings"] == {"primary": {KOTO: 0}, "confirm": {KOTO: 0}}
    assert out["basis"]["primary"]["events"][KOTO] == "no intensity observed in any recent earthquake"
    assert "within 300 km" in out["basis"]["confirm"]["events"][KOTO]


def test_the_usgs_abstains_when_it_has_an_earthquake_the_agency_does_not_report_for_the_ward():
    near_tokyo = copy.deepcopy(USGS_FEATURE)
    near_tokyo["geometry"]["coordinates"] = [140.2, 35.5, 40]
    out = read([KOTO], agency(reports=[]), catalogue(features=[near_tokyo]))
    assert out["readings"] == {"primary": {KOTO: 0}}
    assert any("no intensity of its own" in text for text in out["notes"])


def test_an_old_earthquake_is_not_read():
    out = read([AMAKUSA], now=NOW + 25 * 3600)
    assert out["basis"]["primary"]["values"] == {AMAKUSA: 0}


def test_a_silent_agency_is_an_abstention_not_a_zero():
    out = read([AMAKUSA], agency(status=503))
    assert out["readings"] == {} and any("official source" in text for text in out["notes"])
    out = read([AMAKUSA], usgs=catalogue(status=503))
    assert out["readings"] == {"primary": {AMAKUSA: 30}} and any("confirmation source" in text for text in out["notes"])


def test_a_zone_outside_japan_has_no_seismic_source():
    with pytest.raises(sources.SourceNotReady, match="no agency observes"):
        read(["KR-11-140"])


def test_a_report_that_cannot_be_read_is_not_read():
    broken = [dict(JMA_REPORT, cod="+3218.4+13026.5-10000/"), dict(JMA_REPORT, at="2026-11-19 02:22"),
              dict(JMA_REPORT, int=[{"code": "43", "maxi": "9", "city": [{"code": "4351300", "maxi": "9"}]}])]
    assert seismic.jma(agency(reports=broken)) == []
    with pytest.raises(seismic.SeismicNotReady):
        seismic.jma(httpx.Client(base_url="https://jma.test", transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"not": "a list"}))))


def test_the_last_report_issued_for_an_earthquake_stands():
    first = dict(report(**{"4351300": "4"}), ctt="20261119022500")
    assert seismic.jma(agency(reports=[first, JMA_REPORT]))[0].cities["4351300"] == 5.0
    assert seismic.jma(agency(reports=[JMA_REPORT, first]))[0].cities["4351300"] == 5.0

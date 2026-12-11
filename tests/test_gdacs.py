"""GDACS as evidence beside a reading, against events it served on 11 December 2026: the Kumamoto
earthquake of 18 November 2026 (as served), a tropical cyclone and a flood (their properties as
served, the cyclone moved off Osaka for the test)."""
import os
from datetime import datetime, timezone

import httpx
import pytest

from app.oracle import fusion, gdacs, sources
from app.rules import engine as rules_engine
from tests import test_seismic, test_sources

RULES = rules_engine.load_rules(os.environ["RULES_PATH"])
NOW = test_seismic.NOW
KUMAMOTO = (32.6, 130.7)   # the city, about 40 km from the earthquake

EARTHQUAKE = {"type": "Feature", "bbox": [130.4609, 32.2779, 130.4609, 32.2779],
              "geometry": {"type": "Point", "coordinates": [130.4609, 32.2779]},
              "properties": {"eventtype": "EQ", "eventid": 1578017, "episodeid": 1747343, "name": "Earthquake in Japan",
                             "htmldescription": "Green M 5.3 Earthquake in Japan at: 18 Nov 2026 17:22:23.",
                             "alertlevel": "Green", "alertscore": 1, "iscurrent": "false", "country": "Japan",
                             "fromdate": "2026-11-18T17:22:23", "todate": "2026-11-18T17:22:23",
                             "datemodified": "2026-11-18T18:02:48", "iso3": "JPN", "source": "NEIC",
                             "polygonlabel": "Centroid", "Class": "Point_Centroid",
                             "severitydata": {"severity": 5.3, "severitytext": "Magnitude 5.3M, Depth:10km", "severityunit": "M"}}}
FAR_EARTHQUAKE = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [130.6505, -6.0263]},
                  "properties": {"eventtype": "EQ", "eventid": 1578299, "name": "Earthquake in Indonesia", "alertlevel": "Green",
                                 "fromdate": "2026-11-18T16:49:33", "todate": "2026-11-18T16:49:33", "source": "NEIC",
                                 "severitydata": {"severity": 4.5, "severitytext": "Magnitude 4.5M, Depth:124.788km"}}}
CYCLONE = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [134.0, 31.0]},
           "properties": {"eventtype": "TC", "eventid": 1001353, "episodeid": 36, "name": "Tropical Cyclone BERTRAND-27",
                          "alertlevel": "Orange", "iscurrent": "true", "country": "", "fromdate": "2026-12-03T06:00:00",
                          "todate": "2026-12-10T00:00:00", "source": "RSMC",
                          "severitydata": {"severity": 242.776224, "severityunit": "km/h",
                                           "severitytext": "Intense Tropical Cyclone (maximum wind speed of 243 km/h)"}}}


def service(features=(), status=200, calls=None):
    def answer(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(dict(request.url.params))
        if status != 200:
            return httpx.Response(status, text="no")
        kind = request.url.params["eventlist"]
        mine = [f for f in features if f["properties"]["eventtype"] == kind]
        if not mine:
            return httpx.Response(204)   # as served: nothing listed is no body at all
        return httpx.Response(200, json={"type": "FeatureCollection", "features": mine})
    return httpx.Client(base_url="https://gdacs.test", transport=httpx.MockTransport(answer))


def test_the_real_earthquake_is_found_near_the_place_and_the_far_one_is_not():
    calls = []
    found = gdacs.corroborate("earthquake", {"JP-43-101": KUMAMOTO}, RULES, NOW, service([EARTHQUAKE, FAR_EARTHQUAKE], calls=calls))
    assert calls == [{"eventlist": "EQ", "fromDate": "2026-11-11", "toDate": "2026-11-19", "alertlevel": "Green;Orange;Red"}]
    assert found["zones"] == {"JP-43-101": ["EQ 1578017"]}
    assert found["events"] == ["EQ 1578017 Green: Earthquake in Japan, Magnitude 5.3M, Depth:10km, from 2026-11-18T17:22Z, "
                               "source NEIC, 42 km from JP-43-101"]
    assert found["asked"] == "EQ within 300 km, last 3 days"


def test_nothing_listed_is_said_and_an_old_event_is_not_kept():
    assert gdacs.corroborate("earthquake", {"JP-43-101": KUMAMOTO}, RULES, NOW, service())["events"] == ["no alert listed"]
    later = gdacs.corroborate("earthquake", {"JP-43-101": KUMAMOTO}, RULES, NOW + 5 * 86400, service([EARTHQUAKE]))
    assert later["events"] == ["no alert listed"] and later["zones"] == {}


def test_a_hazard_gdacs_does_not_know_and_a_switch_off_ask_nothing(monkeypatch):
    calls = []
    assert gdacs.corroborate("heatwave", {"JP-13-108": (35.67, 139.82)}, RULES, NOW, service(calls=calls)) is None
    assert gdacs.corroborate("earthquake", {}, RULES, NOW, service(calls=calls)) is None
    assert gdacs.address() == "" and gdacs.corroborate("earthquake", {"JP-43-101": KUMAMOTO}, RULES, NOW) is None
    assert calls == []
    monkeypatch.delenv("GDACS_URL")
    assert gdacs.address() == "https://www.gdacs.org"


def test_an_answer_that_cannot_be_read_is_not_read():
    for client in (service(status=503), httpx.Client(base_url="https://gdacs.test", transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=["not", "a", "collection"])))):
        with pytest.raises(gdacs.NotRead):
            gdacs.corroborate("earthquake", {"JP-43-101": KUMAMOTO}, RULES, NOW, client)


def typhoon(gdacs_client):
    return sources.evidence("typhoon", test_sources.BAY, RULES, test_sources.provider(wind=31, wind_max=33),
                            test_sources.agency(), test_sources.NOW, gdacs_client=gdacs_client)


def test_a_reading_carries_what_gdacs_says_and_is_not_changed_by_it(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_URL", "https://wellbian.test")
    monkeypatch.delenv("WELLBIAN_API_KEY", raising=False)
    alone = typhoon(None)
    assert "corroboration" not in alone and "gdacs" not in alone["basis"]["primary"]
    assert any(score >= fusion.TRIGGER for score in alone["readings"]["primary"].values())
    for listed in ([CYCLONE], []):
        out = typhoon(service(listed))
        assert out["readings"] == alone["readings"]
        said = out["basis"]["primary"]["gdacs"]
        assert said["asked"] == "TC within 800 km, last 3 days"
        if listed:
            assert said["events"][0].startswith("TC 1001353 Orange: Tropical Cyclone BERTRAND-27, Intense Tropical Cyclone")
            assert out["detail"][test_sources.BAY[0]]["gdacs"] == "TC 1001353"
        else:
            assert said["events"] == ["no alert listed"]


def test_gdacs_that_does_not_answer_leaves_the_reading_as_it_was(monkeypatch):
    monkeypatch.setenv("WELLBIAN_API_URL", "https://wellbian.test")
    monkeypatch.delenv("WELLBIAN_API_KEY", raising=False)
    alone, out = typhoon(None), typhoon(service(status=503))
    assert out["readings"] == alone["readings"] and out["basis"] == alone["basis"]
    assert out["notes"][-1] == "corroboration: GDACS answered HTTP 503; the readings stand without it"


def test_the_earthquake_reading_carries_it_too():
    rules = {**RULES, "oracle": {**RULES["oracle"], "instruments": {**RULES["oracle"]["instruments"], "zones": {
        **RULES["oracle"]["instruments"]["zones"], test_seismic.AMAKUSA: {"city": "none", "station": "none", "at": [32.46, 130.19]}}}}}
    out = sources.evidence("earthquake", [test_seismic.AMAKUSA], rules, test_seismic.agency(), test_seismic.catalogue(),
                           NOW, gdacs_client=service([EARTHQUAKE]))
    assert out["readings"] == {"primary": {test_seismic.AMAKUSA: 30}, "confirm": {test_seismic.AMAKUSA: 30}}
    assert "EQ 1578017 Green" in out["basis"]["primary"]["gdacs"]["events"][0] and "source NEIC" in out["basis"]["primary"]["gdacs"]["events"][0]

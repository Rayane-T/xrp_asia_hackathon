"""API tests that need no ledger: input validation, demo gating, security headers."""
import pytest
from fastapi.testclient import TestClient

from app.api import main


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(main.keeper, "run_forever", lambda *a, **k: None)
    monkeypatch.setattr(main.watch, "run_forever", lambda *a, **k: None)
    with TestClient(main.app, follow_redirects=False) as c:
        yield c


def _demo(monkeypatch, on: bool):
    monkeypatch.setenv("DEMO_MODE", "1" if on else "0")


def test_simulation_and_review_routes_do_not_exist_outside_demo_mode(client, monkeypatch):
    _demo(monkeypatch, False)
    assert client.post("/sim/disaster", data={"zone_JP-27-104": "54"}).status_code == 404
    assert client.post("/coordinator/household/1/approve").status_code == 404
    assert client.post("/survivor/1/offline").status_code == 404
    assert client.post("/coordinator/fraud/scan").status_code == 404
    assert client.post("/coordinator/fraud/respond", data={"wallet": "rAnything"}).status_code == 404
    assert client.post("/sim/disaster/TY-SIM-1796600000/reports", data={"reports": "worse"}).status_code == 404
    assert client.post("/council/TY-SIM-1796600000/sign", data={"party": "NGO", "outcome": "approve"}).status_code == 404
    assert client.post("/watch/simulate").status_code == 404 and client.post("/watch/check").status_code == 404
    assert client.post("/watch/replay").status_code == 404
    assert client.post("/needs/1/assess").status_code == 404


def test_the_watch_reads_for_real_only_when_the_provider_is_configured(client, monkeypatch):
    _demo(monkeypatch, True)
    monkeypatch.delenv("WELLBIAN_API_URL", raising=False)
    assert client.post("/watch/check").status_code == 409
    started = []
    monkeypatch.setattr(main, "_watch_job", lambda mode: started.append(mode))
    assert client.post("/watch/simulate").status_code == 303 and client.post("/watch/replay").status_code == 303
    monkeypatch.setenv("WELLBIAN_API_URL", "https://wellbian.test")
    assert client.post("/watch/check").status_code == 303
    for _ in range(50):
        if len(started) == 3:
            break
        __import__("time").sleep(0.02)
    assert sorted(started) == ["jebi", "live", "simulated"]


def test_simulation_rejects_malformed_zone_and_level(client, monkeypatch):
    _demo(monkeypatch, True)
    assert client.post("/sim/disaster", data={"zone_JP-27-104": "9"}).status_code == 422
    assert client.post("/sim/disaster", data={"zone_x'; DROP TABLE zones;--": "54"}).status_code == 422
    assert client.post("/sim/disaster", data={}).status_code == 422
    assert client.post("/sim/disaster", data={"zone_JP-27-104": "54", "scenario": "rm -rf"}).status_code == 422
    assert client.post("/sim/disaster", data={"zone_JP-27-104": "54", "hazard": "meteor"}).status_code == 422
    # a wind speed is not a valid level for a flood
    assert client.post("/sim/disaster", data={"zone_JP-27-104": "54", "hazard": "flood"}).status_code == 422


def test_unknown_donor_layer_is_404(client):
    assert client.get("/donor/EVIL").status_code == 404
    assert client.get("/frag/donor/../../etc").status_code == 404


def test_security_headers_on_every_response(client):
    r = client.get("/donor/NGO")
    assert r.status_code == 200
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_message_parameter_is_escaped(client):
    r = client.get("/donor/NGO")  # page with no user input renders
    assert "<script>alert" not in r.text
    from app import db
    try:
        db.one("SELECT 1 AS ok")
    except Exception:
        pytest.skip("needs Postgres")
    r = client.get("/survivor/1", params={"msg": "<script>alert(1)</script>"})
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;" in r.text


def test_cross_site_post_and_unknown_host_are_refused(client, monkeypatch):
    _demo(monkeypatch, True)
    evil = client.post("/coordinator/fraud/scan", headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403
    assert client.post("/coordinator/fraud/scan", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/donor/NGO", headers={"Host": "rebound.evil.example"}).status_code == 403
    assert client.get("/donor/NGO", headers={"Origin": "http://testserver"}).status_code == 200


def test_ground_reports_route_validates_its_input(client, monkeypatch):
    _demo(monkeypatch, True)
    assert client.post("/sim/disaster/TY-SIM-1796600000/reports", data={"reports": "apocalypse"}).status_code == 422
    assert client.post("/sim/disaster/x';DROP TABLE disasters;--/reports", data={"reports": "worse"}).status_code == 422


def test_council_sign_route_validates_its_input(client, monkeypatch):
    _demo(monkeypatch, True)
    sign = "/council/TY-SIM-1796600000/sign"
    assert client.post(sign, data={"party": "NGO", "outcome": "pay_double"}).status_code == 422
    assert client.post(sign, data={"party": "x';--", "outcome": "approve"}).status_code == 422
    assert client.post(sign, data={"outcome": "approve"}).status_code == 422
    assert client.post("/council/not-a-disaster/sign", data={"party": "NGO", "outcome": "approve"}).status_code == 422
    assert client.post("/council/not-a-disaster/open").status_code == 422
    assert client.post("/coordinator/review/TY-SIM-1796600000/approve").status_code == 404  # the single key is gone


def test_field_report_routes_validate_their_input_and_exist_only_in_demo_mode(client, monkeypatch):
    form = {"disaster": "TY-SIM-1796600000", "agent": "Field-Sato", "zone": "JP-27-125",
            "text": "Many houses are uninhabitable and families were evacuated."}
    _demo(monkeypatch, False)
    assert client.post("/field/report", data=form).status_code == 404
    assert client.post("/field/review/TY-SIM-1796600000").status_code == 404
    _demo(monkeypatch, True)
    assert client.post("/field/report", data={**form, "zone": "x';--"}).status_code == 422
    assert client.post("/field/report", data={**form, "agent": "<script>"}).status_code == 422
    assert client.post("/field/report", data={**form, "disaster": "x'; DROP TABLE disasters;--"}).status_code == 422
    assert client.post("/field/report", data={k: v for k, v in form.items() if k != "text"}).status_code == 422
    assert client.post("/field/report", data={**form, "text": "x" * 9000}).status_code == 422
    assert client.post("/field/review/not a disaster").status_code == 422
    assert client.get("/frag/field", params={"agent": "Field-Nobody", "disaster": "TY-SIM-1796600000"}).status_code == 404
    # a cross-site page cannot file a report in the operator's browser
    assert client.post("/field/report", data=form, headers={"origin": "https://evil.example"}).status_code == 403


def test_field_page_renders_and_escapes_what_agents_write(client, monkeypatch):
    from app import db
    try:
        db.one("SELECT 1 AS ok FROM field_reports LIMIT 1")
    except Exception:
        pytest.skip("needs Postgres with the field_reports table")
    r = client.get("/field", params={"msg": "<script>alert(1)</script>"})
    assert r.status_code == 200 and "Field agent" in r.text and "<script>alert" not in r.text


def test_live_reading_route_validates_its_input_and_exists_only_in_demo_mode(client, monkeypatch):
    started = []
    monkeypatch.setattr(main, "_run_live", lambda *args: started.append(args))
    monkeypatch.setenv("WELLBIAN_API_URL", "https://wellbian.test")
    _demo(monkeypatch, False)
    assert client.post("/live/disaster", data={"hazard": "typhoon", "zone_JP-13-108": "1"}).status_code == 404
    _demo(monkeypatch, True)
    assert client.post("/live/disaster", data={"hazard": "heatwave", "zone_JP-23-111": "1"}).status_code == 422
    assert client.post("/live/disaster", data={"hazard": "meteor", "zone_JP-13-108": "1"}).status_code == 422
    assert client.post("/live/disaster", data={"hazard": "typhoon"}).status_code == 422
    assert client.post("/live/disaster", data={"hazard": "typhoon", "zone_JP-23-111": "1"}).status_code == 422  # not covered
    assert client.post("/live/disaster", data={"hazard": "typhoon", "zone_x'; DROP TABLE zones;--": "1"}).status_code == 422
    assert not started
    monkeypatch.delenv("WELLBIAN_API_URL")
    assert client.post("/live/disaster", data={"hazard": "typhoon", "zone_JP-13-108": "1"}).status_code == 409
    monkeypatch.setenv("WELLBIAN_API_URL", "https://wellbian.test")
    assert client.post("/live/disaster", data={"hazard": "typhoon", "zone_JP-13-108": "1"}).status_code == 303
    import time
    deadline = time.time() + 2
    while not started and time.time() < deadline:
        time.sleep(0.01)
    assert started and started[0][1:] == ("typhoon", ["JP-13-108"]) and started[0][0].startswith("TY-LIVE-")

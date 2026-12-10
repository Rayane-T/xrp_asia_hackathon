"""The identity provider (Sumsub): request signing, webhook signature, and what the bridge does
with a verdict. Sumsub and the ledger are replaced by stand-ins; the session logic runs on
Postgres and is skipped without it."""
import hashlib
import hmac
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db
from app.api import main, verify_app
from app.identity import kyc


def _db_ready() -> bool:
    try:
        db.one("SELECT 1 FROM kyc_sessions LIMIT 1")
        return True
    except Exception:
        return False


needs_db = pytest.mark.skipif(not _db_ready(), reason="needs Postgres with the kyc_sessions table")


@pytest.fixture()
def sumsub(monkeypatch):
    """A stand-in for Sumsub's API. `world` holds what Sumsub would know."""
    monkeypatch.setenv("SUMSUB_APP_TOKEN", "sbx:test-token")
    monkeypatch.setenv("SUMSUB_SECRET_KEY", "test-secret")
    monkeypatch.setenv("SUMSUB_WEBHOOK_SECRET", "hook-secret")
    monkeypatch.delenv("SUMSUB_MATCH_REGISTRY", raising=False)
    world = {"applicants": {}, "calls": [], "down": False}

    def request(method, url, content=None, headers=None, timeout=None):
        path = url.replace(kyc.API, "")
        world["calls"].append((method, path))
        expected = kyc.signature("test-secret", int(headers["X-App-Access-Ts"]), method, path, content or b"")
        assert headers["X-App-Token"] == "sbx:test-token" and headers["X-App-Access-Sig"] == expected
        if world["down"]:
            raise httpx.ConnectError("no route")
        if path == "/resources/accessTokens/sdk":
            body = json.loads(content)
            world["applicants"].setdefault(body["userId"], {"id": "app-" + body["userId"][-6:], "status": {
                "reviewStatus": "init"}, "info": {}})
            return httpx.Response(200, json={"token": "_act-sbx-token", "userId": body["userId"]})
        for user, person in world["applicants"].items():
            if path == f"/resources/applicants/-;externalUserId={user}/one":
                return httpx.Response(200, json={"id": person["id"], "info": person["info"]})
            if path == f"/resources/applicants/{person['id']}/status":
                return httpx.Response(200, json=person["status"])
            if path == f"/resources/applicants/{person['id']}/status/testCompleted":
                person["status"] = {"reviewStatus": "completed", "reviewResult": json.loads(content)}
                return httpx.Response(200, json={"ok": 1})
        return httpx.Response(404, json={"description": "Applicant not found", "code": 404})

    monkeypatch.setattr(kyc.httpx, "request", request)
    return world


@pytest.fixture()
def ledger(monkeypatch):
    """Stand-in for the ledger: records which households got a credential and a release."""
    done = {"issued": [], "claimed": []}
    monkeypatch.setattr(kyc.verify, "issue_and_accept", lambda hid: done["issued"].append(hid) or {})
    monkeypatch.setattr(verify_app.verify, "credential_on_ledger", lambda h: h["id"] in done["issued"])
    monkeypatch.setattr(verify_app.verify, "claim", lambda hid: done["claimed"].append(hid) or [{}, {}])
    return done


@pytest.fixture()
def household(monkeypatch):
    monkeypatch.setenv("REGISTRY_SALT", "test-salt")
    from app import registry
    with db.connect() as conn:
        conn.execute("INSERT INTO zones (zone_code, name, prefecture) VALUES ('JP-27-107', 'Minato', 'JP-27') "
                     "ON CONFLICT DO NOTHING")
        row = conn.execute(
            "INSERT INTO households (household_hash, national_id_hash, zone_code, address, members, category, "
            "wallet_address) VALUES (%s, %s, 'JP-27-107', 'x', 1, 'none', 'rTestWallet11111111111111111111') "
            "RETURNING id", (hashlib.sha256(str(id(conn)).encode() + __import__("os").urandom(8)).hexdigest(),
                             registry.salted_hash("nid", "DOC-12345"))).fetchone()
    yield row["id"]
    with db.connect() as conn:
        conn.execute("DELETE FROM fraud_events WHERE household_id = %s", (row["id"],))
        conn.execute("DELETE FROM kyc_sessions WHERE household_id = %s", (row["id"],))
        conn.execute("DELETE FROM households WHERE id = %s", (row["id"],))


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(main.keeper, "run_forever", lambda *a, **k: None)
    monkeypatch.setattr(main.watch, "run_forever", lambda *a, **k: None)
    monkeypatch.setenv("DEMO_MODE", "1")
    with TestClient(main.app, follow_redirects=False) as c:
        yield c


def _applicant(world):
    return next(iter(world["applicants"].values()))


# ------------------------------------------------------------------ no database needed
def test_request_signature_is_hmac_of_timestamp_method_path_and_body():
    expected = hmac.new(b"s3cret", b'1700000000POST/resources/accessTokens/sdk{"a":1}', hashlib.sha256).hexdigest()
    assert kyc.signature("s3cret", 1700000000, "post", "/resources/accessTokens/sdk", b'{"a":1}') == expected


def test_webhook_digest_needs_the_secret_and_refuses_sha1(monkeypatch):
    monkeypatch.setenv("SUMSUB_WEBHOOK_SECRET", "hook-secret")
    raw = b'{"type":"applicantReviewed"}'
    good = hmac.new(b"hook-secret", raw, hashlib.sha256).hexdigest()
    assert kyc.webhook_digest_ok(raw, good, "HMAC_SHA256_HEX") and kyc.webhook_digest_ok(raw, good, "")
    assert kyc.webhook_digest_ok(raw, hmac.new(b"hook-secret", raw, hashlib.sha512).hexdigest(), "HMAC_SHA512_HEX")
    assert not kyc.webhook_digest_ok(raw + b" ", good, "HMAC_SHA256_HEX")
    assert not kyc.webhook_digest_ok(raw, hmac.new(b"hook-secret", raw, hashlib.sha1).hexdigest(), "HMAC_SHA1_HEX")
    monkeypatch.delenv("SUMSUB_WEBHOOK_SECRET")
    assert not kyc.webhook_digest_ok(raw, hmac.new(b"", raw, hashlib.sha256).hexdigest(), "HMAC_SHA256_HEX")


def test_an_answer_counts_only_when_the_review_is_completed():
    assert kyc.verdict({"reviewStatus": "completed", "reviewResult": {"reviewAnswer": "GREEN"}}) == "green"
    assert kyc.verdict({"reviewStatus": "completed", "reviewResult": {"reviewAnswer": "RED"}}) == "red"
    assert kyc.verdict({"reviewStatus": "pending", "reviewResult": {"reviewAnswer": "GREEN"}}) == "pending"
    assert kyc.verdict({"reviewStatus": "completed"}) == "pending" and kyc.verdict({}) == "pending"


def test_provider_routes_do_not_exist_without_keys(client, monkeypatch):
    for name in ("SUMSUB_APP_TOKEN", "SUMSUB_SECRET_KEY", "SUMSUB_WEBHOOK_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert client.post("/webhooks/sumsub", content=b"{}").status_code == 404
    assert client.get("/verify").status_code == 303


# ------------------------------------------------------------------ with Postgres
@needs_db
def test_green_verdict_issues_the_credential_once_and_releases_the_aid(client, sumsub, ledger, household):
    page = f"/api/verify/{household}"
    state = client.get(page).json()
    assert state["provider"] == "sumsub" and not state["verified"] and state["check"] is None
    assert client.post(page + "/session").json() == {"token": "_act-sbx-token"}
    assert client.post(page + "/session").status_code == 200 and len(sumsub["applicants"]) == 1  # same check continued
    user = next(iter(sumsub["applicants"]))
    assert user.startswith("relief-") and len(user) == 39  # random: Sumsub learns nothing about the household
    assert client.post(page + "/check").json()["check"]["state"] == "pending" and ledger["issued"] == []
    _applicant(sumsub)["status"] = {"reviewStatus": "completed", "reviewResult": {"reviewAnswer": "GREEN"}}
    state = client.post(page + "/check").json()
    assert state["verified"] and state["check"]["state"] == "approved" and state["message"].startswith("Verified. 2")
    client.post(page + "/check")
    assert ledger["issued"] == [household] and ledger["claimed"] == [household]


@needs_db
def test_red_verdict_issues_nothing_and_a_new_check_is_a_new_applicant(client, sumsub, ledger, household):
    page = f"/api/verify/{household}"
    client.post(page + "/session")
    assert client.post(page + "/sandbox-verdict", json={"answer": "RED"}).json()["check"]["state"] == "rejected"
    assert ledger["issued"] == []
    assert db.one("SELECT count(*) AS n FROM fraud_events WHERE household_id = %s", (household,))["n"] == 1
    client.post(page + "/session")
    assert len(sumsub["applicants"]) == 2
    assert client.post(page + "/sandbox-verdict", json={"answer": "GREEN"}).json()["verified"]
    assert client.post(page + "/sandbox-verdict", json={"answer": "MAYBE"}).status_code == 422


@needs_db
def test_sandbox_verdict_is_demo_only_and_needs_an_open_check(client, sumsub, ledger, household, monkeypatch):
    page = f"/api/verify/{household}"
    assert client.post(page + "/sandbox-verdict", json={"answer": "GREEN"}).status_code == 409
    client.post(page + "/session")
    monkeypatch.setenv("DEMO_MODE", "0")
    assert client.post(page + "/sandbox-verdict", json={"answer": "GREEN"}).status_code == 404
    assert ledger["issued"] == []


@needs_db
def test_webhook_triggers_a_read_of_the_verdict_and_cannot_forge_one(client, sumsub, ledger, household):
    client.post(f"/api/verify/{household}/session")
    user = next(iter(sumsub["applicants"]))
    raw = json.dumps({"type": "applicantReviewed", "externalUserId": user,
                      "reviewResult": {"reviewAnswer": "GREEN"}, "reviewStatus": "completed"}).encode()
    signed = {"x-payload-digest": hmac.new(b"hook-secret", raw, hashlib.sha256).hexdigest(),
              "x-payload-digest-alg": "HMAC_SHA256_HEX"}
    assert client.post("/webhooks/sumsub", content=raw, headers={"x-payload-digest": "00"}).status_code == 401
    # correctly signed, but Sumsub's own API still says the review is not finished: nothing happens
    assert client.post("/webhooks/sumsub", content=raw, headers=signed).status_code == 200 and ledger["issued"] == []
    _applicant(sumsub)["status"] = {"reviewStatus": "completed", "reviewResult": {"reviewAnswer": "GREEN"}}
    assert client.post("/webhooks/sumsub", content=raw, headers=signed).status_code == 200
    assert ledger["issued"] == [household] and ledger["claimed"] == [household]
    assert client.post("/webhooks/sumsub", content=raw, headers=signed).status_code == 200
    assert ledger["issued"] == [household]


@needs_db
def test_with_registry_matching_the_document_number_must_be_the_registrys(client, sumsub, ledger, household, monkeypatch):
    monkeypatch.setenv("SUMSUB_MATCH_REGISTRY", "1")
    page = f"/api/verify/{household}"
    client.post(page + "/session")
    _applicant(sumsub)["info"] = {"idDocs": [{"idDocType": "PASSPORT", "number": "SOMEONE-ELSE"}]}
    state = client.post(page + "/sandbox-verdict", json={"answer": "GREEN"}).json()
    assert state["check"]["state"] == "rejected" and "registry" in state["check"]["detail"] and ledger["issued"] == []
    client.post(page + "/session")
    list(sumsub["applicants"].values())[-1]["info"] = {"idDocs": [{"number": "DOC-12345"}]}
    assert client.post(page + "/sandbox-verdict", json={"answer": "GREEN"}).json()["verified"]


@needs_db
def test_household_on_hold_gets_no_check_and_no_credential(client, sumsub, ledger, household):
    page = f"/api/verify/{household}"
    client.post(page + "/session")
    db.execute("UPDATE households SET status = 'hold' WHERE id = %s", (household,))
    assert client.post(page + "/sandbox-verdict", json={"answer": "GREEN"}).json()["check"]["state"] == "rejected"
    assert client.post(page + "/session").status_code == 409 and ledger["issued"] == []


@needs_db
def test_sumsub_unreachable_decides_nothing(client, sumsub, ledger, household):
    page = f"/api/verify/{household}"
    client.post(page + "/session")
    sumsub["down"] = True
    assert client.post(page + "/check").status_code == 502 and client.post(page + "/session").status_code == 502
    assert kyc.current(household)["state"] == "started" and ledger["issued"] == []


@needs_db
def test_without_keys_the_page_falls_back_to_the_simulated_check(client, ledger, household, monkeypatch):
    for name in ("SUMSUB_APP_TOKEN", "SUMSUB_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    calls = []

    def simulated(hid, national_id, face_ok, delegate=None):
        calls.append((hid, national_id, face_ok))
        if national_id != "DOC-12345" or not face_ok:
            raise PermissionError("ID check failed")
        ledger["issued"].append(hid)

    monkeypatch.setattr(verify_app.verify, "verify_and_issue", simulated)
    page = f"/api/verify/{household}"
    assert client.get(page).json()["provider"] == "simulated"
    assert client.post(page + "/session").status_code == 409
    assert client.post(page + "/simulated", json={"national_id": "WRONG", "face_ok": True}).json()["message"] == \
        "Refused: ID check failed"
    state = client.post(page + "/simulated", json={"national_id": "DOC-12345", "face_ok": True}).json()
    assert state["verified"] and state["message"].startswith("Verified")
    assert client.get("/verify/999999").status_code == 404


@needs_db
def test_the_page_allows_sumsubs_frame_and_camera_and_no_other_page_does(client, household):
    page = client.get(f"/verify/{household}")
    if page.status_code == 503:
        pytest.skip("the React page is not built")
    assert "frame-src https://*.sumsub.com" in page.headers["content-security-policy"]
    assert "camera=" in page.headers["permissions-policy"] and '<div id="root">' in page.text
    other = client.get("/donor/NGO").headers
    assert other["content-security-policy"] == "default-src 'self'; frame-ancestors 'none'"
    assert "permissions-policy" not in other

"""The dashboard against a real ledger, through its own routes: what a person does in the demo.

Every other ledger test calls the modules directly. This one presses the buttons: a simulated
disaster from the coordinator page, the three views, a wrong and a right ID check on the
survivor page, a claim with no network, ground reports, a hold, the council's signatures, and
the fraud scan. Skipped without a node, Postgres and bootstrap.
"""
import re
import time
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from app import db, registry, xrpl_client as xc
from app.api import main
from app.oracle import attest, cycle
from app.rules import engine as rules_engine
from app.config import get_settings
from app.secrets_store import KeyStore


def _ready() -> bool:
    try:
        xc.ledger_time()
        db.one("SELECT 1 AS ok")
        return KeyStore().has("AgentA") and KeyStore().has(attest.COUNCIL)
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _ready(), reason="needs a node, Postgres and bootstrap")
ZONE = "JP-27-125"  # Suminoe: enough households, and the prefecture layer pays there


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    monkeypatch.setattr(main.keeper, "run_forever", lambda *a, **k: None)
    monkeypatch.setattr(main.watch, "run_forever", lambda *a, **k: None)  # the test sweeps by hand
    with TestClient(main.app, follow_redirects=False) as c:
        yield c


def _job(disaster_id: str, until: str, timeout: float = 180.0) -> str:
    """Wait for the background job of a disaster to say `until` (a regular expression)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = main._jobs.get(disaster_id, "")
        if re.search(until, status):
            return status
        assert not status.startswith("failed"), status
        time.sleep(0.5)
    raise AssertionError(f"job of {disaster_id} never said {until!r}; last: {main._jobs.get(disaster_id)!r}")


def _message(response) -> str:
    """The message a form answers with, carried in the redirect back to the page."""
    assert response.status_code == 303, response.text
    return unquote(response.headers["location"])


def _national_id(household_id: int) -> str:
    wanted = db.one("SELECT household_hash FROM households WHERE id = %s", (household_id,))["household_hash"]
    return next(r["national_id"] for r in registry.synthetic_households()
                if registry.salted_hash("household", r["key"]) == wanted)


def _wait_for_next_review(disaster_id: str) -> None:
    rules = rules_engine.load_rules(get_settings().rules_path)
    every = int(rules["oracle"]["review"]["every"]["demo_seconds"])
    latest = attest.read_attestation(
        db.one("SELECT attestation_hash FROM disasters WHERE id = %s", (disaster_id,))["attestation_hash"])
    while xc.ledger_time() - latest["date"] <= every:
        time.sleep(1)


def test_a_whole_demo_through_the_dashboard(client):
    # ---- coordinator: a simulated typhoon, started from the form
    before = set(main._jobs)
    r = client.post("/sim/disaster", data={"hazard": "typhoon", "scenario": "normal", f"zone_{ZONE}": "29"})
    assert r.status_code == 303
    disaster_id = (set(main._jobs) - before).pop()
    status = _job(disaster_id, r"escrows created|no attestation")
    created = int(re.match(r"(\d+) escrows created, 0 failed", status).group(1))
    assert created > 0

    page = client.get("/frag/coordinator")
    assert page.status_code == 200 and disaster_id in page.text and "first payment" in page.text
    assert client.get("/coordinator").status_code == 200
    donor = client.get("/frag/donor/NATIONAL")
    assert donor.status_code == 200 and disaster_id in donor.text
    assert client.get("/donor/NATIONAL").status_code == 200 and client.get("/survivor").status_code == 200
    assert client.get("/healthz").json()["ok"] is True

    funded = [r["household_id"] for r in db.query(
        "SELECT household_id FROM allocations WHERE disaster_id = %s AND state = 'open' "
        "GROUP BY household_id ORDER BY household_id", (disaster_id,))]
    assert len(funded) >= 2
    online, offline = funded[0], funded[1]

    # ---- survivor, online: a wrong id releases nothing, the right one releases the grants
    assert client.get(f"/survivor/{online}").status_code == 200
    assert client.get(f"/frag/survivor/{online}").status_code == 200
    wrong = client.post(f"/survivor/{online}/verify", data={"national_id": "not-my-id", "face_ok": "on"})
    assert "Refused" in _message(wrong)
    no_face = client.post(f"/survivor/{online}/verify", data={"national_id": _national_id(online)})
    assert "Refused" in _message(no_face)
    assert db.one("SELECT count(*) AS n FROM allocations WHERE disaster_id = %s AND household_id = %s "
                  "AND state = 'released'", (disaster_id, online))["n"] == 0
    right = client.post(f"/survivor/{online}/verify", data={"national_id": _national_id(online), "face_ok": "on"})
    assert re.search(r"Verified\. [1-9]\d* grant", _message(right)), _message(right)
    released = db.query("SELECT finish_hash FROM allocations WHERE disaster_id = %s AND household_id = %s "
                        "AND state = 'released'", (disaster_id, online))
    assert released and all(xc.tx_lookup(r["finish_hash"])["validated"] for r in released)
    assert "aid_received" in client.get(f"/frag/survivor/{online}").text or "arrived" in client.get(
        f"/frag/survivor/{online}").text

    # ---- survivor, no network: the claim crosses the simulated mesh, or the page says it did not
    answer = client.post(f"/survivor/{offline}/offline")
    message = _message(answer)
    assert "Refused" not in message, message
    if "Receipt received on the phone" in message and "refused" not in message:
        assert db.one("SELECT count(*) AS n FROM allocations WHERE disaster_id = %s AND household_id = %s "
                      "AND state = 'released'", (disaster_id, offline))["n"] > 0
    assert client.get(f"/frag/survivor/{offline}").status_code == 200

    # ---- coordinator: ground reports that confirm the instruments change nothing
    _wait_for_next_review(disaster_id)
    assert client.post(f"/sim/disaster/{disaster_id}/reports", data={"reports": "confirm"}).status_code == 303
    assert "no change" in _job(disaster_id, r"review (signed|not signed|held)")

    # ---- a flood of alarming reports is held; the council page appears, with the debate
    _wait_for_next_review(disaster_id)
    assert client.post(f"/sim/disaster/{disaster_id}/reports", data={"reports": "far_worse"}).status_code == 303
    assert "held for the council" in _job(disaster_id, r"review (signed|not signed|held)")
    page = client.get("/frag/coordinator").text
    assert "Hold council" in page and f"/council/{disaster_id}/sign" in page
    # while a review is held, no new batch is taken
    assert client.post(f"/sim/disaster/{disaster_id}/reports", data={"reports": "worse"}).status_code == 409

    # ---- three parties sign the same outcome from the page: the decision goes on the ledger
    state = cycle.council_state(disaster_id)
    grants_before = db.one("SELECT count(*) AS n FROM allocations WHERE disaster_id = %s", (disaster_id,))["n"]
    for i, party in enumerate(("NGO", "Municipality", "Prefecture"), start=1):
        r = client.post(f"/council/{disaster_id}/sign", data={"party": party, "outcome": "approve"})
        assert r.status_code == 303, r.text
        if i < state["quorum"]:
            assert f"{i} of {state['quorum']}" in _job(disaster_id, r"signature recorded: %d of" % i)
            assert cycle.pending_hold(disaster_id) is not None
    assert "top up" in _job(disaster_id, r"review (signed|not signed)")
    assert cycle.pending_hold(disaster_id) is None
    # a party cannot sign once the hold is decided
    assert client.post(f"/council/{disaster_id}/sign",
                       data={"party": "National", "outcome": "approve"}).status_code == 409
    latest = attest.read_attestation(
        db.one("SELECT attestation_hash FROM disasters WHERE id = %s", (disaster_id,))["attestation_hash"])
    assert latest["outcome"] == "top_up" and latest["approved"]
    rules = rules_engine.load_rules(get_settings().rules_path)
    assert attest.read_council_decision(latest["approval"], rules)["signers"] == ["Municipality", "NGO", "Prefecture"]
    assert db.one("SELECT count(*) AS n FROM allocations WHERE disaster_id = %s AND tranche > 1",
                  (disaster_id,))["n"] > 0
    assert db.one("SELECT count(*) AS n FROM allocations WHERE disaster_id = %s",
                  (disaster_id,))["n"] > grants_before
    page = client.get("/frag/coordinator").text
    assert "held, then approved by the council" in page and "top up" in page

    # ---- fraud scan from the page: runs against the ledger and leaves the page standing
    assert client.post("/coordinator/fraud/scan").status_code == 303
    assert client.get("/frag/coordinator").status_code == 200
    # a wallet the scan never flagged cannot be frozen from the page
    assert client.post("/coordinator/fraud/respond",
                       data={"wallet": KeyStore().address("Keeper")}).status_code == 404


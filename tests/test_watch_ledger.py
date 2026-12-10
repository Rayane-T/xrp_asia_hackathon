"""The typhoon watch against a real ledger. Named to run after the other ledger tests: the typhoon
it attests reaches every ward of the bay, and the households it pays would be found already
covered by the tests that follow. Skipped without a node, Postgres and bootstrap.
"""
import time

import pytest
from fastapi.testclient import TestClient

from app import db, xrpl_client as xc
from app.api import main
from app.oracle import attest, cycle, watch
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


def test_the_watch_attests_a_played_typhoon_on_the_ledger_once(client):
    """The four readings of the played typhoon through the real path: only the landfall is
    attested, by the agent of the bulletin and the agent of the wind, and marked simulated."""
    rules = rules_engine.load_rules(get_settings().rules_path)
    checks = watch.play(rules, pause=0, running=lambda hazard, rules: {})  # earlier tests left typhoons running
    assert [c["outcome"] for c in checks[:3]] == ["nothing to attest"] * 3
    landfall = checks[3]
    assert landfall["outcome"].startswith("attested by "), landfall
    disaster = db.one("SELECT * FROM disasters WHERE id = %s", (landfall["disaster"],))
    assert disaster["simulated"] and disaster["hazard"] == "typhoon"
    on_ledger = attest.read_attestation(disaster["attestation_hash"])
    bay = {"JP-27-104", "JP-27-107", "JP-27-108", "JP-27-113", "JP-27-125"}
    assert set(on_ledger["scores"]) == bay and all(60 <= s < 80 for s in on_ledger["scores"].values())  # tier 2, not Tokyo
    assert on_ledger["simulated"] and {"AgentA", "AgentB"} <= set(on_ledger["signers"])
    first = cycle.timeline(landfall["disaster"])[0]
    assert first["signers"] >= 2
    # at the next reading the typhoon is still there: the wards it pays are followed by reviews, not attested again
    assert watch.running_zones("typhoon", rules).keys() >= bay
    again_client, agency = watch.simulated_clients(watch.STEPS[-1], time.time())
    again = watch.tick(rules, again_client, agency, simulated=True)
    assert again["outcome"] == "nothing to attest" and "followed by its reviews" in again["zones"][ZONE]["verdict"]
    page = client.get("/frag/coordinator").text
    assert "Typhoon watch" in page and landfall["disaster"] in page and "typhoon here now" in page
    # leave the pool as it was found: this typhoon locked aid in every ward of the bay
    from app.disburse import keeper
    last = db.one("SELECT max(cancel_after) AS t FROM allocations WHERE disaster_id = %s", (landfall["disaster"],))["t"]
    while last and xc.ledger_time() <= int(last) + 1:
        time.sleep(1)
    deadline = time.time() + 300  # one cancel per escrow, each waits for a ledger
    while time.time() < deadline:   # an escrow can be cancelled only once a closed ledger is past its expiry
        keeper.sweep()
        if not db.one("SELECT count(*) AS n FROM allocations WHERE disaster_id = %s AND state = 'open'",
                      (landfall["disaster"],))["n"]:
            break
        time.sleep(2)
    else:
        raise AssertionError("the played typhoon's escrows were not all cancelled")

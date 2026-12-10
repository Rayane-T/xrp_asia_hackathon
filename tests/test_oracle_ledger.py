"""Ledger tests for the oracle committee. Skipped without a node, Postgres and bootstrap."""
import time
from pathlib import Path

import pytest
from xrpl.models.transactions import AccountSet

from app import db, xrpl_client as xc
from app.disburse import engine
from app.oracle import attest, cycle, field, intake, review, simulate
from app.rules import engine as rules_engine
from app.secrets_store import KeyStore
from app.config import get_settings


def _ready() -> bool:
    try:
        xc.ledger_time()
        db.one("SELECT 1 AS ok")
        return KeyStore().has("AgentA") and KeyStore().has(attest.COUNCIL)
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _ready(), reason="needs a node, Postgres and bootstrap")


def _ctx():
    settings = get_settings()
    rules = rules_engine.load_rules(settings.rules_path)
    return rules, rules["hazards"]["typhoon"]["weights"], rules_engine.rules_hash(settings.rules_path)


def test_committee_master_key_cannot_sign():
    ks = KeyStore()
    committee = ks.wallet("OracleCommittee")
    with pytest.raises(Exception) as err:
        xc.submit(AccountSet(account=committee.address), committee)
    assert "tefMASTER_DISABLED" in str(err.value)


def test_one_agent_alone_cannot_attest():
    ks = KeyStore()
    rules, weights, rh = _ctx()
    tx = attest.build(ks.address("OracleCommittee"), "LONE", "typhoon", {"JP-27-104": 90.0}, rh, "00", True)
    with pytest.raises(Exception) as err:
        xc.submit_multisigned(tx, [ks.wallet("AgentA")])
    assert "tefBAD_QUORUM" in str(err.value)


def test_outsider_signatures_are_rejected():
    from xrpl.wallet import Wallet
    ks = KeyStore()
    rules, weights, rh = _ctx()
    tx = attest.build(ks.address("OracleCommittee"), "FAKE", "typhoon", {"JP-27-104": 90.0}, rh, "00", True)
    with pytest.raises(Exception) as err:
        xc.submit_multisigned(tx, [Wallet.create(), Wallet.create()])
    assert "tefBAD_SIGNATURE" in str(err.value)


def test_no_attestation_when_two_sources_are_silent():
    rules, weights, rh = _ctx()
    readings = {"primary": simulate.typhoon({"JP-27-104": "54"}, rules)["primary"]}
    assert attest.attest("SILENT", "typhoon", readings, weights, rh, True)["attested"] is False


def test_attestation_with_two_of_three_then_disbursement_from_the_ledger():
    rules, weights, rh = _ctx()
    disaster_id = f"ATT-{int(time.time())}"
    readings = simulate.typhoon({"JP-27-108": "47"}, rules, drop_agent="reports")
    out = attest.attest(disaster_id, "typhoon", readings, weights, rh, True)
    assert out["attested"] and out["signers"] == ["AgentA", "AgentB"]
    att = attest.read_attestation(out["hash"])
    assert att["disaster_id"] == disaster_id and att["scores"]["JP-27-108"] >= 80 and att["simulated"]
    summary = engine.run_from_attestation(out["hash"])
    assert summary["disaster"] == disaster_id
    row = db.one("SELECT attestation_hash, simulated FROM disasters WHERE id = %s", (disaster_id,))
    assert row["attestation_hash"] == out["hash"] and row["simulated"]


def test_engine_refuses_a_transaction_that_is_not_a_committee_attestation():
    ks = KeyStore()
    keeper = ks.wallet("Keeper")
    other = xc.submit(AccountSet(account=keeper.address), keeper)
    with pytest.raises(PermissionError):
        engine.run_from_attestation(other["hash"])


def test_faulty_sensor_is_outvoted_and_its_refusal_is_on_record():
    rules, weights, rh = _ctx()
    disaster_id = f"FLT-{int(time.time())}"
    readings = simulate.typhoon({"JP-13-108": "47"}, rules, scenario="faulty_sensor", seed=disaster_id)
    out = attest.attest(disaster_id, "typhoon", readings, weights, rh, True)
    assert out["attested"] and out["signers"] == ["AgentA", "AgentC"]
    assert "does not support a payout" in out["refusals"]["AgentB"]
    assert attest.read_attestation(out["hash"])["signers"] == ["AgentA", "AgentC"]
    log = db.query("SELECT performative, sender FROM oracle_messages WHERE disaster_id = %s ORDER BY seq",
                   (disaster_id,))
    assert [r["performative"] for r in log] == ["INFORM"] * 3 + ["PROPOSE", "ACCEPT", "REJECT", "ACCEPT"]


def test_lone_alarm_and_dishonest_coordinator_produce_no_attestation():
    rules, weights, rh = _ctx()
    lone = simulate.typhoon({"JP-13-108": "47"}, rules, scenario="lone_alarm", seed="l")
    assert attest.attest(f"LONE-{int(time.time())}", "typhoon", lone, weights, rh, True)["attested"] is False
    calm = simulate.typhoon({"JP-13-108": "29"}, rules, seed="c")
    out = attest.attest(f"CHEAT-{int(time.time())}", "typhoon", calm, weights, rh, True,
                        tamper=lambda scores: {z: 100.0 for z in scores})
    assert out["attested"] is False and len(out["refusals"]) == 3


def test_three_agreeing_agents_attest_a_flood():
    """A second hazard, from the rules alone. All three accept: only the quorum's signatures are
    submitted, so the fee still fits."""
    rules, _, rh = _ctx()
    disaster_id = f"FL-{int(time.time())}"
    readings = simulate.event("flood", {"JP-27-104": "450"}, rules, seed=disaster_id)
    out = attest.attest(disaster_id, "flood", readings, rules["hazards"]["flood"]["weights"], rh, True)
    assert out["attested"] and out["signers"] == ["AgentA", "AgentB", "AgentC"]
    att = attest.read_attestation(out["hash"])
    assert att["hazard"] == "flood" and 70 <= att["scores"]["JP-27-104"] <= 95


def _wait_for_next_review(rules):
    """Reviews follow a fixed rhythm on the ledger's clock: wait until the next one is due."""
    start = xc.ledger_time()
    while xc.ledger_time() - start <= review.seconds(rules["oracle"]["review"]["every"], rules) + 1:
        time.sleep(1)


def test_council_master_key_cannot_decide_alone():
    ks = KeyStore()
    account = ks.wallet(attest.COUNCIL)
    with pytest.raises(Exception) as err:
        xc.submit(AccountSet(account=account.address), account)
    assert "tefMASTER_DISABLED" in str(err.value)


def test_review_cycle_no_change_hold_council_decision_and_top_up():
    """Minutes after the event two instrument agents attest tier 1 and a first escrow goes out.
    Then ground reports arrive in batches, and each batch starts a review:
    too soon (refused), no change (signed, no money), a surprising batch (held, debated, set aside
    by three council members), the same again (held, debated, approved by three: top up), then a
    lighter batch (no change, nothing taken back). The audit replays the chain from the ledger."""
    rules, weights, rh = _ctx()
    zone = "JP-27-113"
    disaster_id = f"ST-SIM-{int(time.time())}"
    instruments = simulate.event("typhoon", {zone: "29"}, rules, drop_agent="reports", seed=disaster_id)
    first = attest.attest(disaster_id, "typhoon", instruments, weights, rh, True)
    assert first["attested"] and first["signers"] == ["AgentA", "AgentB"]
    engine.run_from_attestation(first["hash"])

    def grants():
        return db.query("SELECT household_id, layer, tranche, amount, tier, state FROM allocations WHERE "
                        "disaster_id = %s AND state <> 'failed' ORDER BY household_id, layer, tranche", (disaster_id,))

    before = grants()
    assert before and {r["tier"] for r in before} == {1}
    confirm = simulate.review_readings(instruments, None, 0, "confirm")
    surprising = simulate.review_readings(instruments, None, 0, "far_worse")

    # 1. Reports that confirm the instruments: signed, on the ledger, and no money moves.
    _wait_for_next_review(rules)
    quiet = cycle.run_review(disaster_id, confirm)
    # 2. Another review right behind it is not opened: the rhythm is fixed.
    early = cycle.run_review(disaster_id, surprising)
    assert early["attested"] is False and "too soon" in early["reason"]
    assert quiet["attested"] and quiet["decision"] == "no_change" and quiet["summary"]["created"] == 0
    att = attest.read_attestation(quiet["hash"])
    assert (att["revision"], att["previous"], att["outcome"]) == (2, first["hash"], "no_change")
    assert att["scores"] == attest.read_attestation(first["hash"])["scores"]
    assert grants() == before

    # 3. Reports far above the instruments: nobody signs. The council's agents debate, and the
    #    parties sign. Two signatures decide nothing; the third puts the decision on the ledger.
    _wait_for_next_review(rules)
    held = cycle.run_review(disaster_id, surprising)
    assert held["attested"] is False and held["decision"] == "hold" and held["signers"] == []
    state = held["council"]
    assert state["quorum"] == 3 and len(state["parties"]) == 5 and state["recommended"] in state["options"]
    assert {m["sender"] for m in state["debate"]} >= {"National", "NGO", "Municipality", "Facilitator"}
    assert cycle.sign(disaster_id, "National", "set_aside")["signatures"] == 1
    with pytest.raises(PermissionError):
        cycle.sign(disaster_id, "National", "approve")                          # one signature per party
    assert cycle.sign(disaster_id, "Municipality", "approve")["signatures"] == 1  # a different outcome
    assert cycle.sign(disaster_id, "Coordinator", "set_aside")["signatures"] == 2
    assert cycle.pending_hold(disaster_id) and grants() == before                 # two of five: still held
    aside = cycle.sign(disaster_id, "Prefecture", "set_aside")
    assert aside["decision"] == "set_aside" and cycle.pending_hold(disaster_id) is None and grants() == before
    decided = attest.read_council_decision(aside["council_tx"], rules)
    assert decided["outcome"] == "set_aside" and decided["signers"] == ["Coordinator", "National", "Prefecture"]
    # A decision to set aside lifts nothing, even cited by a review of exactly those readings.
    cheat = attest.attest(disaster_id, "typhoon", surprising, rules["oracle"]["revision_weights"], rh, True,
                          revision=3, previous=quiet["hash"], rules=rules, approval={"tx": aside["council_tx"]})
    assert cheat["attested"] is False

    # 4. The same reports again. This time three parties sign to approve, and the review runs
    #    again under their decision.
    again = cycle.run_review(disaster_id, surprising)
    assert again["decision"] == "hold"
    assert cycle.council_state(disaster_id)["signed"] == {}                       # a new hold, a new ballot
    cycle.sign(disaster_id, "NGO", "approve")
    cycle.sign(disaster_id, "Municipality", "approve")
    approved = cycle.sign(disaster_id, "Prefecture", "approve")
    assert approved["attested"] and approved["decision"] == "top_up", approved
    att = attest.read_attestation(approved["hash"])
    assert att["revision"] == 3 and att["previous"] == quiet["hash"] and att["approved"]
    assert att["approval"] == approved["council_tx"]
    assert attest.read_council_decision(att["approval"], rules)["signers"] == ["Municipality", "NGO", "Prefecture"]
    assert approved["summary"]["created"] > 0 and approved["summary"]["raised"] == [zone]
    assert engine.run_from_attestation(approved["hash"])["created"] == 0        # applying it twice adds nothing
    rows = grants()
    firsts = {(r["household_id"], r["layer"]): r for r in rows if r["tranche"] == 1}
    tops = {(r["household_id"], r["layer"]): r for r in rows if r["tranche"] == 3}
    assert tops and all(r["tier"] == 2 for r in tops.values())
    assert all(firsts[k]["state"] in ("open", "released") for k in firsts)       # nothing was taken back
    for key, top in tops.items():                                                # first + top-up stays within the cap
        if key in firsts:
            assert top["amount"] > 0 and firsts[key]["amount"] + top["amount"] <= {"NATIONAL": 2000, "PREFECTURE": 800, "NGO": 600}[key[1]]

    # 5. A review that does not follow the latest attestation is refused.
    stale = attest.attest(disaster_id, "typhoon", confirm, rules["oracle"]["revision_weights"], rh, True,
                          revision=2, previous="AB" * 32, rules=rules)
    assert stale["attested"] is False
    # A decision cannot be replayed: the council made it for review 3 and for those readings only.
    _wait_for_next_review(rules)
    replay = attest.attest(disaster_id, "typhoon", surprising, rules["oracle"]["revision_weights"], rh, True,
                           revision=4, previous=approved["hash"], rules=rules,
                           approval={"tx": approved["council_tx"]}, block=9)
    assert replay["attested"] is False

    # 6. Lighter damage than measured: signed as no change, nothing is taken back.
    lighter = cycle.run_review(disaster_id, simulate.review_readings(instruments, None, 0, "lighter"))
    assert lighter["attested"] and lighter["decision"] == "no_change" and grants() == rows

    decisions = [r["decision"] for r in cycle.timeline(disaster_id)]
    assert decisions[:3] == ["first payment", "no change", "not opened"]
    assert "held, then set aside by the council" in decisions
    assert "held, then approved by the council" in decisions and "top up" in decisions

    # The audit, from the ledger alone, finds nothing wrong in this disaster's chain.
    import importlib.util
    spec = importlib.util.spec_from_file_location("audit", Path(__file__).resolve().parent.parent / "scripts" / "audit.py")
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    ks = KeyStore()
    settings = get_settings()
    addresses = {"issuer": ks.address("Issuer"), "oracle_committee": ks.address("OracleCommittee"),
                 "oracle_agents": [ks.address(n) for n in attest.AGENTS], "vault_id": ks.meta("vault_id") or "",
                 "hold_council": ks.address(attest.COUNCIL),
                 "council_members": {m["name"]: ks.address(m["account"])
                                     for m in rules["oracle"]["review"]["council"]["members"]},
                 "donors": {c["account"]: ks.address(c["account"]) for c in rules["donors"].values()}}
    report = audit.audit(audit.Ledger(audit.ENDPOINTS["local"]), rules, rules_engine.rules_hash(settings.rules_path),
                         addresses)
    mine = {first["hash"], quiet["hash"], approved["hash"], lighter["hash"]}
    chain = [a for a in report["attestations"] if a["hash"] in mine]
    assert [a["outcome"] for a in chain] == ["", "no_change", "top_up", "no_change"]
    assert [a["approved_by_council"] for a in chain] == [False, False, True, False]
    mine_decisions = [d for d in report["council_decisions"] if d["disaster"] == disaster_id]
    assert [d["outcome"] for d in mine_decisions] == ["set_aside", "approve"]
    assert [f for f in report["findings"] if f["check"] == "S"] == []



def test_ground_reports_from_field_agents_drive_reviews_no_change_top_up_hold_set_aside():
    """After the first payment, accredited field agents write what they see. Each report is
    signed, scored and stored, and the review that follows uses every report that counts:
    moderate damage changes nothing; the same agent's later report of severe damage replaces
    its first and raises the zone one tier; an alarming report from a second agent lifts the
    reading far above the instruments, so the review is held; the council sets it aside, and
    that report no longer counts afterwards."""
    if intake.ready():
        pytest.skip(intake.ready())
    rules, weights, rh = _ctx()
    # A zone the other ledger tests leave alone: overlapping disasters share one cap per
    # household, so a zone that still holds another test's open escrows would get no payment.
    zone = "JP-27-125"
    disaster_id = f"FR-SIM-{int(time.time())}"
    instruments = simulate.event("typhoon", {zone: "29"}, rules, drop_agent="reports", seed=disaster_id)
    first = attest.attest(disaster_id, "typhoon", instruments, weights, rh, True)
    assert first["attested"]
    engine.run_from_attestation(first["hash"])
    assert intake.zones_of(disaster_id) == [zone]

    def send(agent, text):
        report_id = intake.receive(disaster_id, zone, agent, text)
        assert intake.score(report_id, field.KeywordScorer()).usable
        return report_id

    def tranches():
        return {r["tranche"] for r in db.query(
            "SELECT tranche FROM allocations WHERE disaster_id = %s AND state <> 'failed' "
            "AND layer <> 'COMMUNITY'", (disaster_id,))}

    # 1. Moderate damage, in line with the instruments: signed, no money moves.
    moderate = send("Field-Sato", "Several roofs damaged and the main road is blocked. Some families need help.")
    assert not intake.due(disaster_id)[1]                 # the disaster is open for reviews
    _wait_for_next_review(rules)
    quiet = intake.run_review(disaster_id)
    assert quiet["attested"] and quiet["decision"] == "no_change" and tranches() == {1}
    assert db.one("SELECT review_block FROM field_reports WHERE id = %s", (moderate,))["review_block"] == quiet["block"]
    assert intake.waiting(disaster_id) == 0

    # 2. The same agent returns and reports severe damage across the zone: one tier up.
    time.sleep(1.1)
    severe = send("Field-Sato", "Most houses are uninhabitable across the entire district, families evacuated, no water.")
    _wait_for_next_review(rules)
    made, basis, _ = intake.readings(disaster_id)
    up = intake.run_review(disaster_id)
    assert up["attested"] and up["decision"] == "top_up" and up["raised"] == {zone: (1, 2)}, up
    assert up["summary"]["created"] > 0 and tranches() == {1, 3}
    # The reports agent signed which reports its reading rests on, and the ledger carries the
    # evidence hash that covers that reading.
    block = cycle.blocks(disaster_id)[-1]
    assert block["basis"]["reports"] == basis["reports"] and basis["reports"]["reports"] == 1
    assert block["informs"]["reports"] == made["reports"]
    assert attest.read_attestation(up["hash"])["revision"] == 3

    # 3. A second agent reports destruction: the mean is now far above the instruments. Held.
    alarm = send("Field-Tanaka", "Whole blocks collapsed everywhere near the port. People are trapped and several are dead.")
    _wait_for_next_review(rules)
    held = intake.run_review(disaster_id)
    assert held["attested"] is False and held["decision"] == "hold", held
    assert cycle.council_state(disaster_id) is not None
    paid = tranches()
    cycle.sign(disaster_id, "National", "set_aside")
    cycle.sign(disaster_id, "Prefecture", "set_aside")
    done = cycle.sign(disaster_id, "Coordinator", "set_aside")
    assert done["decision"] == "set_aside" and tranches() == paid

    # 4. The report that was set aside no longer counts; the agent's standing report still does.
    assert [r["id"] for r in intake.usable(disaster_id)] == [moderate, severe]
    assert {r["id"]: r["set_aside"] for r in intake.reports(disaster_id)}[alarm] is True
    again = intake.run_review(disaster_id)
    assert again["attested"] and again["decision"] == "no_change" and tranches() == paid

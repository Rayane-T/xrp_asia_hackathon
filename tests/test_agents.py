"""The oracle agents' protocol, without a ledger. Each test is one way the protocol can be abused."""
from pathlib import Path

import pytest
from xrpl.models.transactions.transaction import Transaction
from xrpl.wallet import Wallet

from app.oracle import attest, fusion, review
from app.oracle.agents import Message, OracleAgent, evidence_hash
from app.rules.engine import load_rules

RULES = load_rules(Path(__file__).resolve().parent.parent / "rules.yaml")
W = RULES["hazards"]["typhoon"]["weights"]
RH = "rules-hash"
D = "TY-TEST"
COMMITTEE = Wallet.create().address


@pytest.fixture()
def agents():
    wallets = {n: Wallet.create() for n in attest.AGENTS}
    committee = {n: w.address for n, w in wallets.items()}
    return [OracleAgent(n, attest.AGENT_ROLE[n], wallets[n], committee, attest.AGENT_ROLE, W, RH, COMMITTEE)
            for n in attest.AGENTS]


def run(agents, readings, scores=None, rules_hash=RH, informs=None, swap_tx=None, drop=None):
    """One protocol round. Returns {agent: (message, signed-or-None)}.

    `drop` names an agent whose INFORM the coordinator leaves out of the proposal, after
    everyone heard it on the broadcast.
    """
    published = [m for m in (a.inform(D, "typhoon", readings.get(a.role)) for a in agents) if m]
    if drop:
        for a in agents:
            for m in published:
                a.hear(m)
        informs = [m for m in published if m.sender != drop]
    informs = informs if informs is not None else published
    fused = fusion.zone_scores({m.content["role"]: m.content["subscores"] for m in informs}, W)
    scores = scores if scores is not None else fused
    evidence = evidence_hash(informs)
    tx = attest.build(COMMITTEE, D, "typhoon", scores, rules_hash, evidence, True)
    tx = Transaction.from_dict({**tx.to_dict(), "sequence": 1, "fee": "30", "signing_pub_key": ""})
    proposal = Message(D, "PROPOSE", "Coordinator", {
        "scores": scores, "rules_hash": rules_hash, "evidence": evidence, "simulated": True,
        "informs": [m.to_dict() for m in informs]})
    if swap_tx is not None:
        tx = swap_tx(tx)
    return {a.name: a.evaluate(proposal, tx) for a in agents}, published


def verdicts(out):
    return {name: msg.performative for name, (msg, _) in out.items()}


AGREE = {"primary": {"JP-27-104": 85}, "confirm": {"JP-27-104": 82}, "reports": {"JP-27-104": 90}}


def test_three_agreeing_agents_all_accept_and_sign(agents):
    out, _ = run(agents, AGREE)
    assert set(verdicts(out).values()) == {"ACCEPT"}
    assert all(signed is not None and len(signed.signers) == 1 for _, signed in out.values())


def test_every_reply_is_signed_by_its_agent(agents):
    out, _ = run(agents, AGREE)
    for agent in agents:
        message, _ = out[agent.name]
        assert message.authentic(agent.wallet.address)
        assert not message.authentic(Wallet.create().address)


def test_silent_source_abstains_and_the_other_two_still_decide(agents):
    out, _ = run(agents, {k: v for k, v in AGREE.items() if k != "reports"})
    assert verdicts(out) == {"AgentA": "ACCEPT", "AgentB": "ACCEPT", "AgentC": "REJECT"}
    assert "abstain" in out["AgentC"][0].content["reason"]


def test_faulty_sensor_refuses_with_a_reason_and_is_outvoted(agents):
    out, _ = run(agents, {**AGREE, "confirm": {"JP-27-104": 3}})
    assert verdicts(out) == {"AgentA": "ACCEPT", "AgentB": "REJECT", "AgentC": "ACCEPT"}
    assert "does not support a payout in JP-27-104" in out["AgentB"][0].content["reason"]


def test_one_alarmist_source_cannot_trigger_a_payout(agents):
    out, _ = run(agents, {"primary": {"JP-27-104": 20}, "confirm": {"JP-27-104": 20},
                          "reports": {"JP-27-104": 100}})
    v = verdicts(out)
    assert list(v.values()).count("ACCEPT") < attest.QUORUM


def test_agent_refuses_when_its_reading_contradicts_the_fused_score(agents):
    # All three are above the trigger, but one is far from the consensus value.
    out, _ = run(agents, {"primary": {"JP-27-104": 100}, "confirm": {"JP-27-104": 100},
                          "reports": {"JP-27-104": 45}})
    assert verdicts(out)["AgentC"] == "REJECT"
    assert "contradicts the fused score" in out["AgentC"][0].content["reason"]


def test_dishonest_coordinator_inflating_scores_gets_no_signature(agents):
    out, _ = run(agents, {"primary": {"JP-27-104": 45}, "confirm": {"JP-27-104": 45},
                          "reports": {"JP-27-104": 45}}, scores={"JP-27-104": 100.0})
    assert set(verdicts(out).values()) == {"REJECT"}
    assert all("not the fusion" in m.content["reason"] for m, _ in out.values())


def test_coordinator_cannot_add_a_zone_nobody_reported(agents):
    out, _ = run(agents, AGREE, scores={"JP-27-104": 85.1, "JP-13-108": 90.0})
    assert set(verdicts(out).values()) == {"REJECT"}


def test_coordinator_cannot_alter_or_forge_a_reading(agents):
    _, published = run(agents, AGREE)
    forged = [m if m.sender != "AgentB" else Message(D, "INFORM", "AgentB", {
        "hazard": "typhoon", "role": "confirm", "subscores": {"JP-27-104": 100.0}},
        m.public_key, m.signature) for m in published]
    out, _ = run(agents, AGREE, informs=forged)
    assert set(verdicts(out).values()) == {"REJECT"}
    assert "invalid signature" in out["AgentA"][0].content["reason"]


def test_coordinator_cannot_drop_an_agents_reading(agents):
    _, published = run(agents, AGREE)
    out, _ = run(agents, AGREE, informs=[m for m in published if m.sender != "AgentC"])
    assert verdicts(out)["AgentC"] == "REJECT"
    assert "missing or was altered" in out["AgentC"][0].content["reason"]


def test_outsider_cannot_inject_a_reading(agents):
    _, published = run(agents, AGREE)
    intruder = Message(D, "INFORM", "AgentX", {"hazard": "typhoon", "role": "reports",
                                              "subscores": {"JP-27-104": 100.0}}).signed_by(Wallet.create())
    out, _ = run(agents, AGREE, informs=published + [intruder])
    assert set(verdicts(out).values()) == {"REJECT"}


def test_agents_refuse_a_proposal_made_under_other_rules(agents):
    out, _ = run(agents, AGREE, rules_hash="other-rules")
    assert set(verdicts(out).values()) == {"REJECT"}


def test_transaction_must_carry_exactly_the_proposed_scores(agents):
    published = [a.inform(D, "typhoon", AGREE[a.role]) for a in agents]
    fused = fusion.zone_scores({m.content["role"]: m.content["subscores"] for m in published}, W)
    evidence = evidence_hash(published)
    # The proposal text is honest, the transaction to sign is not.
    tx = attest.build(COMMITTEE, D, "typhoon", {"JP-27-104": 100.0}, RH, evidence, True)
    tx = Transaction.from_dict({**tx.to_dict(), "sequence": 1, "fee": "30", "signing_pub_key": ""})
    proposal = Message(D, "PROPOSE", "Coordinator", {"scores": fused, "rules_hash": RH, "evidence": evidence,
                                                     "simulated": True, "informs": [m.to_dict() for m in published]})
    message, signed = agents[0].evaluate(proposal, tx)
    assert message.performative == "REJECT" and signed is None


def test_agents_never_sign_a_takeover_of_the_committee_account(agents):
    from xrpl.models.transactions import SignerEntry, SignerListSet

    def takeover(_tx):
        return SignerListSet(account=COMMITTEE, signer_quorum=1, sequence=1, fee="30", signing_pub_key="",
                             signer_entries=[SignerEntry(account=Wallet.create().address, signer_weight=1)])

    out, _ = run(agents, AGREE, swap_tx=takeover)
    assert set(verdicts(out).values()) == {"REJECT"}
    assert all(signed is None for _, signed in out.values())
    assert "I only sign attestations" in out["AgentA"][0].content["reason"]


def test_agents_refuse_a_transaction_with_a_different_memo_account_or_fee(agents):
    def other_memo(tx):
        d = tx.to_dict()
        d["memos"] = attest.build(COMMITTEE, "ANOTHER-DISASTER", "typhoon", {"JP-27-104": 85.1}, RH, "00",
                                  False).to_dict()["memos"]
        return Transaction.from_dict(d)

    def other_account(tx):
        return Transaction.from_dict({**tx.to_dict(), "account": Wallet.create().address})

    def huge_fee(tx):
        return Transaction.from_dict({**tx.to_dict(), "fee": "900000000"})

    for swap in (other_memo, other_account, huge_fee):
        out, _ = run(agents, AGREE, swap_tx=swap)
        assert set(verdicts(out).values()) == {"REJECT"}, swap.__name__


def test_coordinator_cannot_raise_a_score_by_dropping_the_reading_that_disagrees(agents):
    """A reads 55, a dishonest B reads 80, C reads 28. With all three the zone is tier 1 (57).
    Dropping C would fuse A and B to 64, tier 2, a larger payout. Everyone heard C, so everyone refuses."""
    readings = {"primary": {"JP-27-104": 55}, "confirm": {"JP-27-104": 80}, "reports": {"JP-27-104": 28}}
    assert fusion.zone_scores(readings, W)["JP-27-104"] < 60
    assert fusion.zone_scores({k: v for k, v in readings.items() if k != "reports"}, W)["JP-27-104"] >= 60
    out, _ = run(agents, readings, drop="AgentC")
    assert set(verdicts(out).values()) == {"REJECT"}
    assert "leaves out" in out["AgentA"][0].content["reason"]


# ---------------------------------------------------------------- review cycle (later revisions)
RW = RULES["oracle"]["revision_weights"]
EVERY = review.seconds(RULES["oracle"]["review"]["every"], RULES)
CLOSE = review.seconds(RULES["oracle"]["review"]["close_after"], RULES)
T0 = 800_000_000  # ledger time of the first attestation
ZONE = "JP-27-104"
DECISION = "DC" * 32  # hash of a council decision, as cited by a review


def readings_at(primary, confirm, reports):
    return {"primary": {ZONE: primary}, "confirm": {ZONE: confirm}, "reports": {ZONE: reports}}


def run_review(agents, readings, before=45.0, revision=2, previous="AA" * 32, informs_revision=None,
               follows=True, now=None, previous_at=T0, outcome=None, scores=None, approve="",
               decided=None):
    """One review round as the proposer would run it. `before` is the score the ledger holds.

    approve: the hold council decided this outcome for exactly this review and these readings.
    decided: what the ledger says about the decision cited instead (None: no such decision)."""
    ledger = {"scores": {ZONE: before}, "date": previous_at, "started": T0}
    for a in agents:
        a.weights, a.rules = RW, RULES
        a.clock = lambda: now if now is not None else previous_at + EVERY
        a.follows = None if follows is None else (lambda d, r, p: ledger if follows else None)
    published = [a.inform(D, "typhoon", readings[a.role], informs_revision or revision) for a in agents]
    if approve:
        decided = {"disaster_id": D, "revision": revision, "digest": review.readings_digest(readings),
                   "outcome": approve}
    approval = {"tx": DECISION} if decided is not None else None
    for a in agents:
        a.council = lambda tx_hash: decided if tx_hash == DECISION else None
    mode = decided["outcome"] if decided and decided["outcome"] in review.LIFTS else ""
    decision = review.decide(ledger["scores"], readings, RW, RULES, approved=mode)
    outcome = outcome or decision.outcome
    scores = scores or decision.scores
    evidence = evidence_hash(published)
    tx = attest.build(COMMITTEE, D, "typhoon", scores, RH, evidence, True, revision, previous, outcome,
                      approval)
    tx = Transaction.from_dict({**tx.to_dict(), "sequence": 1, "fee": "30", "signing_pub_key": ""})
    proposal = Message(D, "PROPOSE", "Coordinator", {
        "scores": scores, "rules_hash": RH, "evidence": evidence, "simulated": True,
        "revision": revision, "previous": previous, "outcome": outcome,
        **({"approval": approval} if approval else {}),
        "informs": [m.to_dict() for m in published]})
    return {a.name: a.evaluate(proposal, tx) for a in agents}


def reasons(out):
    return {name: msg.content.get("reason", "") for name, (msg, _) in out.items()}


def test_review_where_reports_confirm_the_instruments_is_signed_as_no_change(agents):
    out = run_review(agents, readings_at(45, 47, 50))
    assert review.decide({ZONE: 45.0}, readings_at(45, 47, 50), RW, RULES).outcome == "no_change"
    assert set(verdicts(out).values()) == {"ACCEPT"}


def test_review_where_a_zone_climbs_one_tier_is_signed_as_a_top_up(agents):
    decision = review.decide({ZONE: 45.0}, readings_at(55, 57, 78), RW, RULES)
    assert decision.outcome == "top_up" and decision.raised == {ZONE: (1, 2)}
    assert set(verdicts(run_review(agents, readings_at(55, 57, 78))).values()) == {"ACCEPT"}


def test_a_score_that_moves_inside_its_tier_or_goes_down_changes_nothing():
    for readings in (readings_at(50, 52, 58), readings_at(41, 42, 40), readings_at(20, 22, 15)):
        decision = review.decide({ZONE: 45.0}, readings, RW, RULES)
        assert decision.outcome == "no_change" and decision.scores == {ZONE: 45.0}  # never lowered


def test_reports_far_above_the_instruments_are_held_for_the_council(agents):
    readings = readings_at(45, 47, 95)
    decision = review.decide({ZONE: 45.0}, readings, RW, RULES)
    assert decision.outcome == "hold" and "ground reports say 95" in decision.reason
    # A proposer that proposes a top-up anyway gets no signature.
    out = run_review(agents, readings, outcome="top_up", scores={ZONE: 70.0})
    assert set(verdicts(out).values()) == {"REJECT"}
    assert all(r.startswith("hold for the council") for r in reasons(out).values())


def test_a_jump_of_two_tiers_in_one_review_is_held_for_the_council():
    decision = review.decide({ZONE: 45.0}, readings_at(80, 82, 92), RW, RULES)
    assert decision.outcome == "hold" and "tier 1 to tier 3" in decision.reason


def test_a_council_decision_on_the_ledger_lifts_the_hold(agents):
    readings = readings_at(60, 62, 95)  # reports 34 points above the instruments
    assert review.decide({ZONE: 45.0}, readings, RW, RULES).outcome == "hold"
    out = run_review(agents, readings, approve="approve")
    assert set(verdicts(out).values()) == {"ACCEPT"}
    signed = out["AgentA"][1].to_xrpl()["Memos"][0]["Memo"]["MemoData"]
    assert DECISION in bytes.fromhex(signed).decode()  # the review cites the decision on the ledger


def test_a_partial_decision_lets_a_zone_climb_one_tier_and_no_more(agents):
    readings = readings_at(80, 82, 92)  # would go from tier 1 to tier 3
    full = review.decide({ZONE: 45.0}, readings, RW, RULES, "approve")
    part = review.decide({ZONE: 45.0}, readings, RW, RULES, "partial")
    assert full.raised == {ZONE: (1, 3)} and part.raised == {ZONE: (1, 2)}
    assert part.scores == {ZONE: 79.9} and part.outcome == "top_up"
    assert set(verdicts(run_review(agents, readings, approve="partial")).values()) == {"ACCEPT"}
    # Under a partial decision, a proposer that writes the full score anyway gets no signature.
    over = run_review(agents, readings, approve="partial", scores=full.scores)
    assert set(verdicts(over).values()) == {"REJECT"}
    # The next review may take the remaining tier by itself: one tier is no longer a jump.
    later = review.decide(part.scores, readings, RW, RULES)
    assert later.outcome == "top_up" and later.raised == {ZONE: (2, 3)}


def test_a_decision_for_other_readings_another_review_or_to_set_aside_lifts_nothing(agents):
    readings = readings_at(60, 62, 95)
    good = {"disaster_id": D, "revision": 2, "digest": review.readings_digest(readings), "outcome": "approve"}
    for wrong in ({**good, "digest": review.readings_digest(readings_at(60, 62, 70))},  # other readings
                  {**good, "revision": 3},                                             # another review
                  {**good, "disaster_id": "TY-OTHER"},                                 # another disaster
                  {**good, "outcome": "set_aside"},                                    # the council said no
                  {**good, "outcome": "anything"}):
        out = run_review(agents, readings, decided=wrong, outcome="top_up", scores={ZONE: 77.9})
        assert set(verdicts(out).values()) == {"REJECT"}, wrong
        assert all("not the hold council's decision" in r for r in reasons(out).values())


def test_an_agent_without_a_ledger_lookup_lifts_no_hold(agents):
    readings = readings_at(60, 62, 95)
    out = run_review(agents, readings, approve="approve")
    assert set(verdicts(out).values()) == {"ACCEPT"}
    # The same round again, but the agents have no way to read the council's decision.
    for a in agents:
        a._own.clear(), a._heard.clear()
    ledger = {"scores": {ZONE: 45.0}, "date": T0, "started": T0}
    published = [a.inform(D, "typhoon", readings[a.role], 2) for a in agents]
    scores = review.decide(ledger["scores"], readings, RW, RULES, "approve").scores
    evidence = evidence_hash(published)
    tx = attest.build(COMMITTEE, D, "typhoon", scores, RH, evidence, True, 2, "AA" * 32, "top_up",
                      {"tx": DECISION})
    tx = Transaction.from_dict({**tx.to_dict(), "sequence": 1, "fee": "30", "signing_pub_key": ""})
    proposal = Message(D, "PROPOSE", "Coordinator", {
        "scores": scores, "rules_hash": RH, "evidence": evidence, "simulated": True, "revision": 2,
        "previous": "AA" * 32, "outcome": "top_up", "approval": {"tx": DECISION},
        "informs": [m.to_dict() for m in published]})
    for a in agents:
        a.council = None
    assert {a.evaluate(proposal, tx)[0].performative for a in agents} == {"REJECT"}


def test_even_an_approved_review_needs_each_source_to_support_the_payout(agents):
    # Instruments below the trigger: no approval makes their agents vouch for a payment.
    out = run_review(agents, readings_at(20, 22, 100), before=45.0, approve="approve")
    assert verdicts(out)["AgentA"] == "REJECT" and verdicts(out)["AgentB"] == "REJECT"


def test_coordinator_cannot_call_a_top_up_no_change_or_the_reverse(agents):
    out = run_review(agents, readings_at(55, 57, 78), outcome="no_change", scores={ZONE: 45.0})
    assert set(verdicts(out).values()) == {"REJECT"}
    assert "not the one the rules give" in reasons(out)["AgentA"]
    out = run_review(agents, readings_at(45, 47, 50), outcome="top_up", scores={ZONE: 62.0})
    assert set(verdicts(out).values()) == {"REJECT"}


def test_a_review_that_comes_before_its_time_is_refused(agents):
    out = run_review(agents, readings_at(55, 57, 78), now=T0 + EVERY - 1)
    assert set(verdicts(out).values()) == {"REJECT"}
    assert "too soon" in reasons(out)["AgentA"]


def test_a_closed_disaster_accepts_no_more_reviews(agents):
    out = run_review(agents, readings_at(55, 57, 78), now=T0 + CLOSE + 1)
    assert "closed" in reasons(out)["AgentA"]
    limit = RULES["oracle"]["review"]["max_reviews"]
    out = run_review(agents, readings_at(55, 57, 78), revision=limit + 2)
    assert "already had" in reasons(out)["AgentA"]


def test_review_is_refused_when_the_earlier_attestation_cannot_be_confirmed(agents):
    out = run_review(agents, readings_at(55, 57, 78), follows=False)
    assert set(verdicts(out).values()) == {"REJECT"}
    assert "does not follow" in reasons(out)["AgentA"]
    out = run_review(agents, readings_at(55, 57, 78), follows=None)  # no ledger check, no signature
    assert set(verdicts(out).values()) == {"REJECT"}


def test_readings_signed_for_one_review_cannot_be_reused_in_another(agents):
    out = run_review(agents, readings_at(55, 57, 78), informs_revision=1)
    assert set(verdicts(out).values()) == {"REJECT"}
    assert "another stage" in reasons(out)["AgentA"]


def test_a_first_attestation_cannot_name_a_previous_one_and_a_revision_must():
    with pytest.raises(ValueError):
        attest.build(COMMITTEE, D, "typhoon", {"JP-27-104": 85.0}, RH, "00", True, 1, "AA" * 32)
    with pytest.raises(ValueError):
        attest.build(COMMITTEE, D, "typhoon", {"JP-27-104": 85.0}, RH, "00", True, 2, "")


# ---------------------------------------------------------------- the one review ahead of the rhythm
def early_readings(primary, confirm):
    return {"primary": {ZONE: primary}, "confirm": {ZONE: confirm}}


def test_only_the_first_review_from_the_two_instruments_may_come_ahead_of_the_rhythm():
    every = review.seconds(RULES["oracle"]["review"]["every"], RULES)
    both = early_readings(60, 75)
    assert review.is_early(2, 1000, 1001, both, "typhoon", RULES)
    assert not review.is_early(3, 1000, 1001, both, "typhoon", RULES)                      # once per disaster
    assert not review.is_early(2, 1000, 1000 + every, both, "typhoon", RULES)              # on time: an ordinary review
    assert not review.is_early(2, 1000, 1001, {**both, "reports": {ZONE: 90}}, "typhoon", RULES)   # no ground report
    assert not review.is_early(2, 1000, 1001, {"confirm": {ZONE: 75}}, "typhoon", RULES)   # wind alone
    assert not review.is_early(2, 1000, 1001, both, "flood", RULES)                        # no official source
    no_exception = {**RULES, "oracle": {**RULES["oracle"], "review": {
        k: v for k, v in RULES["oracle"]["review"].items() if k != "early_rise"}}}
    assert not review.is_early(2, 1000, 1001, both, "typhoon", no_exception)
    assert "too soon" in review.timing_problem(2, 1000, 900, 1001, RULES)
    assert review.timing_problem(2, 1000, 900, 1001, RULES, early=True) == ""
    closed = 900 + review.seconds(RULES["oracle"]["review"]["close_after"], RULES) + 1
    assert "closed" in review.timing_problem(2, closed - 1, 900, closed, RULES, early=True)   # the other limits stay


def test_an_early_review_raises_one_tier_at_most_and_only_where_both_instruments_stand():
    rise = review.decide_early({ZONE: 56.5}, early_readings(59.5, 74.9), RW, RULES)
    assert rise.outcome == "top_up" and rise.raised == {ZONE: (1, 2)} and rise.scores[ZONE] == pytest.approx(65.7, abs=0.05)
    assert review.decide_early({ZONE: 56.5}, early_readings(55, 58), RW, RULES).outcome == "no_change"
    # the wind alone, far above a bulletin that says little: the pair is set aside, nothing rises
    assert review.decide_early({ZONE: 45.0}, early_readings(41, 100), RW, RULES).outcome == "no_change"
    # two tiers measured: one is given now, at the top of it; the rest waits for the rhythm
    capped = review.decide_early({ZONE: 45.0}, early_readings(85, 90), RW, RULES)
    assert capped.raised == {ZONE: (1, 2)} and capped.scores[ZONE] == 79.9
    # it never adds a ward and never lowers one
    other = review.decide_early({ZONE: 70.0}, {"primary": {ZONE: 50, "JP-27-999": 90}, "confirm": {ZONE: 50, "JP-27-999": 90}}, RW, RULES)
    assert other.outcome == "no_change" and other.scores == {ZONE: 70.0}
    strict = {**RULES, "oracle": {**RULES["oracle"], "review": {
        **RULES["oracle"]["review"], "early_rise": {"max_tiers": 1, "each_signal": "tier"}}}}
    assert review.decide_early({ZONE: 56.5}, early_readings(59.5, 74.9), RW, strict).outcome == "no_change"
    assert review.decide_early({ZONE: 56.5}, early_readings(60.2, 74.9), RW, strict).outcome == "top_up"

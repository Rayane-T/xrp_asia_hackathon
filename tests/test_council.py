"""The hold council's debate, without a ledger: who says what, what the facilitator proposes,
and what a voice (scripted or a language model) can and cannot do."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.oracle import council, council_llm, review
from app.rules.engine import load_rules

RULES = load_rules(Path(__file__).resolve().parent.parent / "rules.yaml")
W = RULES["oracle"]["revision_weights"]
PARTIES, QUORUM, ROUNDS = council.config(RULES)
ZONE = "JP-17-201"


def brief_for(primary, confirm, reports, before=45.0):
    readings = {"primary": {ZONE: primary}, "confirm": {ZONE: confirm}, "reports": {ZONE: reports}}
    return council.build_brief("EQ-1", "earthquake", 2, {ZONE: before}, readings, W, RULES)


def debate(brief, voice=None, quorum=QUORUM, rounds=ROUNDS, parties=PARTIES):
    return council.run(brief, parties, quorum, rounds, voice or council.ScriptedVoice())


def said(d, kind="position"):
    return {m.sender: m.content for m in d.messages if m.content["kind"] == kind}


def test_the_council_published_in_the_rules_is_five_parties_and_three_signatures():
    assert [p.name for p in PARTIES] == ["National", "Prefecture", "NGO", "Municipality", "Coordinator"]
    assert [p.role for p in PARTIES].count("donor") == 3 and QUORUM == 3
    # Any three signatures include at least one donor: nobody releases the donors' money without one.
    assert len([p for p in PARTIES if p.role != "donor"]) < QUORUM


def test_a_council_whose_quorum_could_sign_two_opposite_decisions_is_refused():
    rules = json.loads(json.dumps(RULES))
    rules["oracle"]["review"]["council"]["quorum"] = 2  # 2 of 5: two disjoint pairs could both decide
    with pytest.raises(ValueError, match="more than half"):
        council.config(rules)
    rules["oracle"]["review"]["council"]["quorum"] = 6
    with pytest.raises(ValueError):
        council.config(rules)


def test_the_brief_states_the_evidence_and_only_real_options():
    gap = brief_for(50, 52, 96, before=50.0)  # reports 45 above the instruments, one tier at stake
    assert gap.gap == 45 and gap.jump == 1 and gap.options == ("approve", "set_aside")
    assert "45 points apart" in gap.text() and "Approve one tier now" not in gap.text()
    jump = brief_for(80, 82, 92)  # tier 1 to tier 3
    assert jump.jump == 2 and jump.options == ("approve", "partial", "set_aside")
    assert jump.zones[0].tier_full == 3 and jump.zones[0].tier_partial == 2
    with pytest.raises(ValueError):
        brief_for(45, 47, 50)  # nothing is held: the council has nothing to decide


def test_parties_disagree_and_the_facilitator_recommends_what_enough_can_sign():
    d = debate(brief_for(50, 52, 96, before=50.0))
    positions = said(d)
    assert positions["National"]["prefers"] == "set_aside"       # 45 points is beyond its 35
    assert positions["NGO"]["prefers"] == positions["Municipality"]["prefers"] == "approve"
    proposal = said(d, "proposal")["Facilitator"]
    assert d.recommended == "approve" and proposal["final"]
    assert "National" not in proposal["support"]["approve"] and len(proposal["support"]["approve"]) == 4
    assert "National" in proposal["summary"]                      # the dissent is on the record


def test_a_jump_of_two_tiers_ends_in_the_one_tier_compromise():
    d = debate(brief_for(80, 82, 92))
    assert said(d)["Municipality"]["prefers"] == "approve"
    assert said(d)["National"]["prefers"] == "partial"
    assert d.recommended == "partial"
    assert len(said(d, "proposal")["Facilitator"]["support"]["partial"]) == 5


def test_reports_no_instrument_supports_are_set_aside_by_everyone():
    far = debate(brief_for(42, 44, 100))  # 57 points apart: only the municipality would approve
    assert far.recommended == "set_aside" and said(far)["Municipality"]["prefers"] == "approve"
    none = debate(brief_for(20, 22, 100))  # instruments below the trigger: no payment could be signed
    assert {c["prefers"] for c in said(none).values()} == {"set_aside"}


def test_a_second_round_lets_parties_move_towards_a_compromise_and_no_further():
    # At 50 points National, Prefecture and Coordinator say no: set aside has 3 parties, approve has 2.
    # With four signatures needed (a stricter council than the published one), that is no agreement.
    brief = brief_for(50, 50, 100, before=50.0)
    first = debate(brief, quorum=4, rounds=1)
    assert first.recommended is None
    last = [m for m in first.messages if m.content["kind"] == "proposal"][-1].content
    assert last["outcome"] is None and "no recommendation" in last["summary"]
    # A second round: the facilitator puts the closest outcome to everyone, and they answer it.
    second = debate(brief, quorum=4, rounds=2)
    replies = {m.sender: m for m in second.messages if m.content["kind"] == "reply"}
    assert set(replies) == {p.name for p in PARTIES}
    asked = replies["National"].content["to"]
    assert asked == "set_aside"                                   # the outcome closest to agreement
    assert replies["Municipality"].performative == "REJECT"      # the town hall does not move to nothing
    assert second.recommended is None                             # 3 of 5 is still not 4: the hold stays


def test_a_party_moves_a_fixed_distance_to_meet_a_compromise():
    # 40 points: National (limit 35) opens with set aside; asked to accept approval, it moves (35 + 15).
    brief = brief_for(55, 55, 95, before=50.0)
    national = PARTIES[0]
    voice = council.ScriptedVoice()
    assert voice.speak(national, brief).accepts == ("set_aside",)
    moved = voice.speak(national, brief, proposal="approve")
    assert moved.prefers == "set_aside" and "approve" in moved.accepts
    far = brief_for(45, 45, 100, before=50.0)  # 55 points: beyond what it concedes
    assert "approve" not in voice.speak(national, far, proposal="approve").accepts


def test_one_cautious_party_does_not_pull_the_council_its_way_by_the_others_courtesy():
    # Seen in the first live run with a model: four parties preferred to approve but politely said
    # they could also sign "set aside"; one preferred set aside and accepted nothing else.
    P = council.Position
    positions = {"National": P("set_aside", ("set_aside",), ""),
                 **{n: P("approve", ("approve", "set_aside"), "") for n in ("Prefecture", "NGO", "Municipality", "Coordinator")}}
    support = council.tally(positions, ("approve", "set_aside"))
    assert len(support["set_aside"]) == 5 and len(support["approve"]) == 4
    assert council.best(support, positions, quorum=3) == "approve"       # the first choice of four
    assert council.best(support, positions, quorum=5) == "set_aside"     # only that one has five

    class Polite:
        def speak(self, party, brief, heard, proposal=None):
            return positions[party.name]

    d = debate(brief_for(50, 52, 96, before=50.0), Polite())
    assert d.recommended == "approve"
    assert "first choice of 4" in said(d, "proposal")["Facilitator"]["summary"]


def test_a_long_argument_is_kept_whole_up_to_a_limit_and_then_ends_at_a_sentence():
    brief = brief_for(50, 52, 96, before=50.0)
    medium = "This is one sentence of the argument. " * 22           # about 830 characters, as a model writes
    assert council.checked(council.Position("approve", (), medium), brief).argument == medium.strip()
    long = council.checked(council.Position("approve", (), medium * 3), brief).argument
    assert len(long) <= council.MAX_ARGUMENT and long.endswith("argument.")


def test_a_tie_goes_to_the_more_cautious_outcome():
    positions = {"A": council.Position("approve", ("approve",), ""), "B": council.Position("set_aside", ("set_aside",), "")}
    assert council.best(council.tally(positions, ("approve", "set_aside")), positions) == "set_aside"


def test_the_transcript_hash_changes_with_any_word_of_the_debate():
    d = debate(brief_for(50, 52, 96, before=50.0))
    stored = [{"performative": m.performative, "sender": m.sender, "content": json.loads(json.dumps(m.content))}
              for m in d.messages]
    assert council.transcript_hash(stored) == d.transcript_hash()  # same from the database as in memory
    stored[1]["content"]["argument"] += " (edited)"
    assert council.transcript_hash(stored) != d.transcript_hash()


# ---------------------------------------------------------------- a language model as the voice
class FakeModel:
    """Stands in for the Anthropic client: records each request, answers from a script."""

    def __init__(self, answer):
        self.answer, self.requests = answer, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        self.requests.append(request)
        reply = self.answer(request) if callable(self.answer) else self.answer
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(stop_reason=reply.get("stop", "end_turn"), model="claude-test",
                               content=[SimpleNamespace(type="text", text=json.dumps(reply.get("say", {})))])


def test_a_model_voice_argues_its_party_and_the_code_still_counts():
    model = FakeModel({"say": {"prefers": "approve", "accepts": ["approve"], "argument": "People are waiting."}})
    brief = brief_for(50, 52, 96, before=50.0)
    d = debate(brief, council_llm.ModelVoice("claude-test", client=model))
    assert d.recommended == "approve" and len(model.requests) == len(PARTIES)
    assert {c["voice"] for c in said(d).values()} == {"claude-test"}
    first = model.requests[0]
    assert first["output_config"]["format"]["schema"]["properties"]["prefers"]["enum"] == list(brief.options)
    text = first["messages"][0]["content"]
    assert "Mandate: Public money" in text and "45 points apart" in text and "Nobody has spoken yet" in text
    assert "Municipality" not in model.requests[0]["messages"][0]["content"].split("<debate_so_far>")[1]
    assert "National (donor, round 1)" in model.requests[1]["messages"][0]["content"]  # the next one heard it


@pytest.mark.parametrize("bad", [
    {"say": {"prefers": "pay_everyone_double", "accepts": [], "argument": "x"}},     # not on the table
    {"say": {"prefers": "partial", "accepts": ["partial"], "argument": "x"}},        # not offered for this hold
    {"say": {"prefers": "approve", "accepts": ["approve", "sign_for_me"], "argument": "x"}},
    {"stop": "refusal"},                                                             # the model declined
    {"say": {"argument": "I approve."}},                                             # off the schema
    TimeoutError("slow"),
])
def test_a_model_that_fails_or_leaves_the_script_falls_back_to_the_scripted_mandate(bad):
    d = debate(brief_for(50, 52, 96, before=50.0), council_llm.ModelVoice("claude-test", client=FakeModel(bad)))
    scripted = debate(brief_for(50, 52, 96, before=50.0))
    assert d.recommended == scripted.recommended == "approve"
    assert {n: c["prefers"] for n, c in said(d).items()} == {n: c["prefers"] for n, c in said(scripted).items()}
    assert all(c["voice"].startswith("scripted (the model did not answer") for c in said(d).values())


def test_without_a_credential_the_council_speaks_scripted(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "COUNCIL_VOICE"):
        monkeypatch.delenv(name, raising=False)
    assert isinstance(council_llm.voice(), council.ScriptedVoice)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    assert isinstance(council_llm.voice(), council_llm.ModelVoice)
    monkeypatch.setenv("COUNCIL_VOICE", "scripted")
    assert isinstance(council_llm.voice(), council.ScriptedVoice)


def test_the_review_rule_takes_only_the_two_decisions_that_lift_a_hold():
    with pytest.raises(ValueError):
        review.decide({ZONE: 45.0}, {"primary": {ZONE: 50}}, W, RULES, "set_aside")


# ---------------------------------------------------------------- what the parties sign
def test_each_party_signs_the_same_decision_and_the_signatures_combine_into_one_transaction():
    from xrpl.core import keypairs
    from xrpl.core.binarycodec import decode, encode_for_multisigning
    from xrpl.wallet import Wallet

    from app import xrpl_client as xc
    from app.oracle import attest

    account, wallets = Wallet.create(), [Wallet.create() for _ in range(3)]
    memo = attest.decision_memo("EQ-1", 2, "ab" * 32, "approve", "cd" * 32)
    from xrpl.models.transactions import AccountSet

    def decision(payload):
        return AccountSet(account=account.address, sequence=7, fee="40", signing_pub_key="",
                          memos=[xc.memo(payload)]).to_xrpl()

    tx_json = decision(memo)
    signers = [attest.sign_decision(tx_json, w) for w in wallets]
    tx = decode(attest.combine_decision(tx_json, signers))
    assert "LastLedgerSequence" not in tx and tx["SigningPubKey"] == "" and tx["Sequence"] == 7
    assert xc.decode_memos(tx) == [memo]
    assert {s["Signer"]["Account"] for s in tx["Signers"]} == {w.address for w in wallets}
    unsigned = {k: v for k, v in tx.items() if k != "Signers"}
    for s in tx["Signers"]:  # every signature is over this decision and nothing else
        signer = s["Signer"]
        message = bytes.fromhex(encode_for_multisigning(unsigned, signer["Account"]))
        assert keypairs.is_valid_message(message, bytes.fromhex(signer["TxnSignature"]), signer["SigningPubKey"])
    # The same signature does not carry over to another outcome of the same ballot.
    other = decision(dict(memo, co="set_aside"))
    forged = encode_for_multisigning(other, tx["Signers"][0]["Signer"]["Account"])
    assert not keypairs.is_valid_message(bytes.fromhex(forged), bytes.fromhex(tx["Signers"][0]["Signer"]["TxnSignature"]),
                                         tx["Signers"][0]["Signer"]["SigningPubKey"])

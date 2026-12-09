"""The review cycle as the operator runs it: one review per batch of reports, its record, and
what happens to a hold: the council's debate, the parties' signatures, the decision.

Every round of the protocol is stored in oracle_messages in its own block of 100 step numbers
(block 0 is the first attestation). Steps 0 to 49 of a block are the oracle agents' round; when
that round ends in a hold, steps 50 and up are the hold council's: the debate, the ballot, each
party's signature and the decision. This module reads those blocks back, so the dashboard can
show the whole history of a disaster: each review, its decision and the reason.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Mapping, Optional

from app import db
from app.config import get_settings
from app.disburse import engine
from app.oracle import attest, council, council_llm, review, simulate
from app.oracle.agents import Message
from app.rules import engine as rules_engine
from app.secrets_store import KeyStore

log = logging.getLogger("relief.cycle")
COUNCIL_FROM = 50  # first step number of the council's part of a block
DECIDED_BY = "Council"


def blocks(disaster_id: str) -> List[Dict[str, Any]]:
    out: Dict[int, Dict[str, Any]] = {}
    for m in db.query("SELECT seq, performative, sender, content, created_at FROM oracle_messages "
                      "WHERE disaster_id = %s ORDER BY seq", (disaster_id,)):
        b = out.setdefault(m["seq"] // 100, {"block": m["seq"] // 100, "informs": {}, "propose": None,
                                             "accepts": [], "rejects": {}, "council": [], "decision": None, "basis": {},
                                             "at": m["created_at"], "next_seq": 0})
        b["next_seq"] = m["seq"] + 1
        content = m["content"]
        if m["seq"] % 100 >= COUNCIL_FROM:
            b["council"].append({"performative": m["performative"], "sender": m["sender"], "content": content})
            if m["sender"] == DECIDED_BY and content.get("kind") == "decision":
                b["decision"] = content
        elif m["performative"] == "INFORM":
            b["informs"][content["role"]] = content["subscores"]
            if content.get("basis"):
                b["basis"][content["role"]] = content["basis"]
        elif m["performative"] == "PROPOSE":
            b["propose"] = content
        elif m["performative"] == "ACCEPT":
            b["accepts"].append(m["sender"])
        else:
            b["rejects"][m["sender"]] = content.get("reason", "")
    return [out[k] for k in sorted(out)]


def _attested(block: Mapping[str, Any]) -> bool:
    return len(block["accepts"]) >= attest.QUORUM


def _held(block: Mapping[str, Any]) -> bool:
    return bool(block["propose"]) and block["propose"].get("outcome") == review.HOLD


def pending_hold(disaster_id: str, history: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    """The review waiting for the council, if the latest one ended in a hold and is undecided."""
    history = history if history is not None else blocks(disaster_id)
    if not history:
        return None
    last = history[-1]
    return last if _held(last) and not last["decision"] else None


HOLD_DECISIONS = {review.APPROVE: "held, then approved by the council",
                  review.PARTIAL: "held, then approved for one tier by the council",
                  review.SET_ASIDE: "held, then set aside by the council"}


def timeline(disaster_id: str) -> List[Dict[str, Any]]:
    """One row per review, oldest first: what was decided and why."""
    history = blocks(disaster_id)
    topups = {r["tranche"]: r["n"] for r in db.query(
        "SELECT tranche, count(*) AS n FROM allocations WHERE disaster_id = %s AND state <> 'failed' "
        "GROUP BY tranche", (disaster_id,))}
    rows = []
    for i, b in enumerate(history):
        p = b["propose"] or {}
        outcome = p.get("outcome", "")
        row = {"n": b["block"], "at": b["at"], "label": "First attestation" if b["block"] == 0 else f"Review {b['block']}",
               "signers": len(b["accepts"]), "scores": p.get("scores", {}), "escrows": 0, "waiting": False,
               "approved": bool(p.get("approval"))}
        if b["block"] == 0:
            row["decision"] = "first payment" if _attested(b) else "no payment"
            row["reason"] = ("instruments agree, two agents signed" if _attested(b)
                             else "; ".join(sorted(set(b["rejects"].values()))) or "no zone reached the trigger")
            row["escrows"] = topups.get(1, 0)
        elif outcome == review.HOLD:
            row["reason"] = p.get("reason", "")
            if b["decision"]:
                row["decision"] = HOLD_DECISIONS[b["decision"]["outcome"]]
                row["council"] = ", ".join(b["decision"].get("signers", []))
            elif i < len(history) - 1:
                row["decision"] = "held, left undecided"
            else:
                row["decision"], row["waiting"] = "held for the council", True
        elif outcome == "refused":
            row["decision"], row["reason"] = "not opened", p.get("reason", "")
        elif not _attested(b):
            row["decision"] = "refused by the agents"
            row["reason"] = "; ".join(sorted(set(b["rejects"].values())))
        else:
            row["decision"] = "no change" if outcome == review.NO_CHANGE else "top up"
            row["reason"] = p.get("reason", "")
            if outcome == review.TOP_UP:
                row["escrows"] = topups.get(int(p.get("revision", 0)), 0)
        rows.append(row)
    return rows


def run_review(disaster_id: str, readings: Mapping[str, Mapping[str, float]],
               approval: Optional[Mapping[str, Any]] = None,
               basis: Optional[Mapping[str, Mapping[str, Any]]] = None) -> Dict[str, Any]:
    """One review of an attested disaster with the readings given. Pays only what the ledger says.
    A review that ends in a hold opens the council's debate on it. basis: what a source's reading
    was made from (the ground reports counted), signed by that source with its reading."""
    settings = get_settings()
    rules = rules_engine.load_rules(settings.rules_path)
    # One review of a disaster at a time: two at once could both follow the same attestation.
    with db.advisory_lock(f"review:{disaster_id}"):
        disaster = db.one("SELECT * FROM disasters WHERE id = %s", (disaster_id,))
        if disaster is None or not disaster["attestation_hash"]:
            raise LookupError("no attested disaster with this id")
        latest = attest.read_attestation(disaster["attestation_hash"])
        history = blocks(disaster_id)
        out = attest.attest(disaster_id, disaster["hazard"], readings, rules["oracle"]["revision_weights"],
                            rules_engine.rules_hash(settings.rules_path), simulated=disaster["simulated"],
                            revision=latest["revision"] + 1, previous=disaster["attestation_hash"], rules=rules,
                            approval=approval, block=(history[-1]["block"] + 1) if history else 1, basis=basis)
        if out["attested"]:
            out["summary"] = engine.run_from_attestation(out["hash"])
    if out.get("decision") == review.HOLD:
        try:
            out["council"] = open_council(disaster_id)
        except Exception:  # the hold itself is on record; the debate can be opened again
            log.exception("the council's debate could not be opened")
            out["council"] = None
    return out


# ---------------------------------------------------------------- the hold council
def _store(disaster_id: str, block: Mapping[str, Any], messages: List[Message]) -> None:
    start = max(block["next_seq"], block["block"] * 100 + COUNCIL_FROM)
    if start + len(messages) > (block["block"] + 1) * 100:
        raise RuntimeError("this hold's record is full")
    with db.connect() as conn:
        for seq, m in enumerate(messages, start=start):
            conn.execute("INSERT INTO oracle_messages (disaster_id, seq, performative, sender, content, signature) "
                         "VALUES (%s, %s, %s, %s, %s, %s)",
                         (disaster_id, seq, m.performative, m.sender, json.dumps(m.content), m.signature))


def _ballot_message(disaster_id: str, held: Mapping[str, Any], transcript: str, options: List[str],
                    recommended: Optional[str], rules: Mapping[str, Any]) -> Message:
    ballot = attest.prepare_ballot(disaster_id, int(held["propose"]["revision"]),
                                   review.readings_digest(held["informs"]), transcript, options, rules)
    return Message(disaster_id, "PROPOSE", council.FACILITATOR, {
        "kind": "ballot", "recommended": recommended, "transcript": transcript, **ballot})


def open_council(disaster_id: str) -> Optional[Dict[str, Any]]:
    """Run the debate on the held review and lay out the ballot. Does nothing if it already ran."""
    rules = rules_engine.load_rules(get_settings().rules_path)
    with db.advisory_lock(f"council:{disaster_id}"):
        held = pending_hold(disaster_id)
        if held is None:
            return None
        if not held["council"]:
            disaster = db.one("SELECT * FROM disasters WHERE id = %s", (disaster_id,))
            previous = attest.read_attestation(disaster["attestation_hash"])["scores"]
            parties, quorum, rounds = council.config(rules)
            concerned = db.query("SELECT zone_code, count(*) AS n FROM households WHERE zone_code = ANY(%s) "
                                 "GROUP BY zone_code ORDER BY zone_code",
                                 (sorted({z for values in held["informs"].values() for z in values}),))
            brief = council.build_brief(
                disaster_id, disaster["hazard"], int(held["propose"]["revision"]), previous, held["informs"],
                rules["oracle"]["revision_weights"], rules,
                stakes=[f"Zone {r['zone_code']}: {r['n']} registered households." for r in concerned])
            debate = council.run(brief, parties, quorum, rounds, council_llm.voice())
            _store(disaster_id, held, debate.messages + [_ballot_message(
                disaster_id, held, debate.transcript_hash(), list(brief.options), debate.recommended, rules)])
    return council_state(disaster_id)


def council_state(disaster_id: str, held: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Where the council stands on the held review: the debate, the ballot, who signed what."""
    held = held if held is not None else pending_hold(disaster_id)
    if held is None or not held["council"]:
        return None
    rules = rules_engine.load_rules(get_settings().rules_path)
    parties, quorum, _ = council.config(rules)
    ballot = [m["content"] for m in held["council"] if m["content"].get("kind") == "ballot"][-1]
    signed = {m["sender"]: m["content"]["outcome"] for m in held["council"]
              if m["content"].get("kind") == "signature" and m["content"].get("sequence") == ballot["sequence"]}
    debate = [m for m in held["council"] if m["content"].get("kind") in ("position", "reply", "proposal")]
    last: Dict[str, Dict[str, Any]] = {}
    for m in debate:
        if m["content"]["kind"] != "proposal":
            last[m["sender"]] = m["content"]
    return {"brief": next((m["content"]["text"] for m in held["council"] if m["content"].get("kind") == "brief"), ""),
            "debate": debate, "recommended": ballot.get("recommended"), "options": list(ballot["options"]),
            "labels": council.LABEL, "quorum": quorum, "ballot": ballot, "signed": signed,
            "count": {o: sum(1 for v in signed.values() if v == o) for o in ballot["options"]},
            "parties": [{"name": p.name, "role": p.role, "mandate": p.mandate, "signed": signed.get(p.name),
                         "advice": last.get(p.name)} for p in parties]}


def sign(disaster_id: str, party_name: str, outcome: str) -> Dict[str, Any]:
    """One party signs one outcome for the held review, with its own key. When an outcome has
    the signatures the rules ask for, the decision goes on the ledger, and if it lifts the hold
    the review runs again under it.

    Here every party's key is in the operator's keystore, as every other key of this prototype
    is; a real party signs on its own machine and sends only its signature."""
    rules = rules_engine.load_rules(get_settings().rules_path)
    parties, quorum, _ = council.config(rules)
    party = next((p for p in parties if p.name == party_name), None)
    if party is None:
        raise LookupError("no such council member")
    with db.advisory_lock(f"council:{disaster_id}"):
        held = pending_hold(disaster_id)
        state = council_state(disaster_id, held)
        if held is None or state is None:
            raise LookupError("no review is waiting for the council")
        ballot = state["ballot"]
        if outcome not in ballot["options"]:
            raise ValueError("not an outcome on the table for this hold")
        if attest.council_sequence() != ballot["sequence"]:
            # The council decided another hold meanwhile: these transactions can no longer be
            # applied. A fresh ballot is laid out and signatures start again from none.
            fresh = _ballot_message(disaster_id, held, ballot["transcript"], list(ballot["options"]),
                                    ballot.get("recommended"), rules)
            _store(disaster_id, held, [fresh])
            held = pending_hold(disaster_id)
            ballot, state = fresh.content, council_state(disaster_id, held)
        if party.name in state["signed"]:
            raise PermissionError(f"{party.name} already signed \"{state['signed'][party.name]}\" on this hold")
        wallet = KeyStore().wallet(party.account)
        signer = attest.sign_decision(ballot["options"][outcome], wallet)
        _store(disaster_id, held, [Message(disaster_id, "ACCEPT", party.name, {
            "kind": "signature", "outcome": outcome, "sequence": ballot["sequence"],
            "signer": signer}).signed_by(wallet)])
        held = pending_hold(disaster_id)
        signers = [m for m in held["council"] if m["content"].get("kind") == "signature"
                   and m["content"]["sequence"] == ballot["sequence"] and m["content"]["outcome"] == outcome]
        out: Dict[str, Any] = {"attested": False, "decision": "signed", "outcome": outcome,
                               "signatures": len(signers), "needed": quorum}
        if len(signers) < quorum:
            return out
        # The fee was set for exactly `quorum` signatures: submit the first ones to arrive.
        signers = signers[:quorum]
        tx_hash = attest.submit_decision(ballot["options"][outcome], [m["content"]["signer"] for m in signers])
        _store(disaster_id, held, [Message(disaster_id, "INFORM", DECIDED_BY, {
            "kind": "decision", "outcome": outcome, "tx": tx_hash, "signers": [m["sender"] for m in signers]})])
        readings, basis = held["informs"], held["basis"]
    if outcome not in review.LIFTS:
        return {"attested": False, "decision": review.SET_ASIDE, "council_tx": tx_hash,
                "reason": "set aside by the council: these reports are not acted on"}
    rerun = run_review(disaster_id, readings, {"tx": tx_hash}, basis)
    rerun["council_tx"], rerun["council_outcome"] = tx_hash, outcome
    return rerun


def demo_readings(disaster_id: str, kind: str) -> Dict[str, Dict[str, float]]:
    """Simulation mode: a new batch of field reports arrives for this disaster."""
    history = blocks(disaster_id)
    counted = [b for b in history[1:] if _attested(b) and "reports" in b["informs"]]
    earlier = counted[-1]["informs"]["reports"] if counted else None
    return simulate.review_readings(history[0]["informs"], earlier, len(counted), kind)

"""The oracle as a small multi-agent system.

Three agents, one per data source, each holding its own signing key. They follow a
two-round protocol with FIPA-style performatives:

  round 1  INFORM   each agent publishes its own sub-scores, signed
  round 2  PROPOSE  a coordinator fuses the INFORMs and proposes one attestation
           ACCEPT   an agent that verified the proposal returns its ledger signature
           REJECT   an agent that did not returns a signed, reasoned refusal

The coordinator is not trusted. Before it signs, an agent checks by itself that
  1. every INFORM in the proposal is authentic (signature of a committee member)
     and that its own INFORM is included unaltered;
  2. the proposed scores are exactly the fusion of those INFORMs (it recomputes);
  3. the proposal runs under the rules file the agent itself holds;
  4. its own source supports every zone that would be paid, and does not
     contradict the fused score beyond the dissent tolerance.
Two ACCEPTs are needed, and the ledger enforces that quorum (SignerList, quorum 2).

After the first attestation the same protocol runs again at a fixed rhythm, as ground
reports arrive (see review.py). There the agents also take the decision themselves:
no change, top up, or hold. A hold is a refusal by every agent. It goes to the hold council
(council.py): the parties' agents debate, the parties sign, and only their decision, read
from the ledger and made for exactly those readings, lifts it.

Honest scope: the agents run in one process here. Each is an object that holds only
its own key and only talks through signed messages, so moving one to its own
machine changes the transport, not the protocol.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Callable, Any, Dict, List, Mapping, Optional, Tuple

from xrpl.core import keypairs
from xrpl.core.binarycodec import encode_for_multisigning
from xrpl.models.transactions.transaction import Transaction
from xrpl.transaction import sign
from xrpl.wallet import Wallet

from app.oracle import fusion, review

SCORE_TOLERANCE = 0.01  # recomputed fusion must match the proposal
DISSENT_TOLERANCE = 30.0  # an agent refuses if its own reading is this far from the fused score


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class Message:
    disaster_id: str
    performative: str  # INFORM | PROPOSE | ACCEPT | REJECT
    sender: str  # agent name, or "Coordinator"
    content: Dict[str, Any]
    public_key: str = ""
    signature: str = ""

    def body(self) -> bytes:
        return _canonical({"d": self.disaster_id, "p": self.performative, "s": self.sender,
                           "c": self.content})

    def signed_by(self, wallet: Wallet) -> "Message":
        return Message(self.disaster_id, self.performative, self.sender, self.content,
                       wallet.public_key, keypairs.sign(self.body(), wallet.private_key))

    def authentic(self, expected_address: str) -> bool:
        """Signature is valid and the key belongs to the expected committee member."""
        try:
            return (keypairs.derive_classic_address(self.public_key) == expected_address
                    and keypairs.is_valid_message(self.body(), bytes.fromhex(self.signature),
                                                  self.public_key))
        except Exception:
            return False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def evidence_hash(informs: List[Message]) -> str:
    """Hash of the signed INFORM set; written into the attestation memo."""
    ordered = sorted(informs, key=lambda m: m.sender)
    return hashlib.sha256(_canonical([[m.sender, m.content, m.signature] for m in ordered])).hexdigest()


@dataclass
class OracleAgent:
    name: str
    role: str  # primary | confirm | reports
    wallet: Wallet
    committee: Mapping[str, str]  # agent name -> address, for every member
    roles: Mapping[str, str]  # agent name -> role
    weights: Mapping[str, float]
    rules_hash: str
    committee_account: str  # the multisigned account the attestation is published from
    # Ledger check used for reviews: (disaster, revision, previous hash) -> what the ledger says
    # about the attestation this one claims to follow, {'scores', 'date', 'started'}, or None if
    # it is not a valid attestation of this disaster that directly precedes this one.
    # Without it an agent signs no review.
    follows: Optional[Callable[[str, int, str], Optional[Mapping[str, Any]]]] = None
    rules: Optional[Mapping[str, Any]] = None  # the agent's own copy of the published rules
    # Ledger check used to lift a hold: decision transaction hash -> what the ledger says the hold
    # council decided, {'disaster_id', 'revision', 'digest', 'outcome', ...}, or None if that is not
    # a validated decision signed by enough council members. Without it an agent lifts no hold.
    council: Optional[Callable[[str], Optional[Mapping[str, Any]]]] = None
    clock: Optional[Callable[[], int]] = None  # ledger time; reviews follow a fixed rhythm
    _own: Dict[str, Message] = field(default_factory=dict)
    _heard: Dict[str, Dict[str, str]] = field(default_factory=dict)  # disaster -> sender -> signature

    # ---- round 1
    def inform(self, disaster_id: str, hazard: str, reading: Optional[Mapping[str, float]],
               revision: int = 1, basis: Optional[Mapping[str, Any]] = None) -> Optional[Message]:
        """Publish this agent's sub-scores. None means the source is silent (abstention).

        basis: what the reading was made from, when the source can name it (for ground reports:
        how many, and their digest, see field.digest). It is signed with the reading."""
        if reading is None:
            return None
        content = {"hazard": hazard, "role": self.role,
                   "subscores": {z: float(v) for z, v in sorted(reading.items())}}
        if basis:
            content["basis"] = dict(basis)
        if revision > 1:
            content["rev"] = revision  # a reading signed for one stage cannot be reused in another
        message = Message(disaster_id, "INFORM", self.name, content).signed_by(self.wallet)
        self._own[disaster_id] = message
        return message

    def hear(self, message: Message) -> None:
        """Round 1 is a broadcast: every agent keeps the INFORMs it heard from the others.

        Later it refuses any proposal that leaves one of them out, so a coordinator cannot
        raise a score by quietly dropping the reading that disagrees.
        """
        if (message.performative == "INFORM" and message.sender in self.committee
                and message.authentic(self.committee[message.sender])):
            self._heard.setdefault(message.disaster_id, {})[message.sender] = message.signature

    def _lifted(self, approval: Any, disaster_id: str, revision: int,
                readings: Mapping[str, Mapping[str, float]]) -> str:
        """How the hold council lifted this hold: 'approve', 'partial', or '' if it did not.

        The agent takes nobody's word for it. It reads the decision on the ledger itself, and
        accepts it only for this disaster, this review and exactly these readings."""
        if not isinstance(approval, Mapping) or not approval.get("tx") or self.council is None:
            return ""
        decided = self.council(str(approval["tx"]))
        if (not decided or decided.get("outcome") not in review.LIFTS
                or decided.get("disaster_id") != disaster_id or int(decided.get("revision", 0)) != revision
                or decided.get("digest") != review.readings_digest(readings)):
            return ""
        return str(decided["outcome"])

    def _transaction_problem(self, proposal: Message, tx: Transaction, proposed: Mapping[str, float]) -> str:
        """An agent signs one thing only: the attestation it would have built itself.

        It rebuilds the expected OracleSet from the proposal and compares every field
        except the ones the network fills in. This is what stops a coordinator from
        slipping in another transaction type (for example a new signer list) or
        another memo under an honest-looking proposal.
        """
        from app.oracle.attest import build  # local import: attest imports this module

        content = proposal.content
        raw = tx.to_xrpl()
        if raw.get("Account") != self.committee_account:
            return "the transaction is not for the committee account"
        if int(raw.get("Fee", "0")) > MAX_FEE_DROPS:
            return "the transaction fee is unreasonably high"
        if _tx_scores(tx) != {z: fusion.ledger_units(s) for z, s in proposed.items()}:
            return "the transaction to sign does not carry the proposed scores"
        own = self._own[proposal.disaster_id]
        try:
            expected = build(self.committee_account, proposal.disaster_id, own.content["hazard"], proposed,
                             self.rules_hash, content["evidence"], bool(content.get("simulated")),
                             int(content.get("revision", 1)), str(content.get("previous", "")),
                             str(content.get("outcome", "")), content.get("approval"))
        except Exception:
            return "the proposal cannot be turned into a valid attestation"
        if _stable_fields(tx) != _stable_fields(expected):
            return "the transaction differs from the attestation described in the proposal"
        return ""

    # ---- round 2
    def evaluate(self, proposal: Message, tx: Transaction) -> Tuple[Message, Optional[Transaction]]:
        """Returns (ACCEPT, the transaction signed by this agent) or (REJECT with a reason, None)."""
        disaster_id = proposal.disaster_id
        reason = self._objection(proposal, tx)
        if reason:
            return Message(disaster_id, "REJECT", self.name, {"reason": reason}).signed_by(self.wallet), None
        signed = sign(tx, self.wallet, multisign=True)
        reply = Message(disaster_id, "ACCEPT", self.name,
                        {"signed_digest": _signing_digest(tx, self.wallet)}).signed_by(self.wallet)
        return reply, signed

    def _objection(self, proposal: Message, tx: Transaction) -> str:
        kind = tx.to_xrpl().get("TransactionType")
        if kind != "OracleSet":
            return f"asked to sign a {kind}, I only sign attestations"
        if int(proposal.content.get("revision", 1)) == 1 and proposal.content.get("approval"):
            return "a first attestation takes no council decision"
        own = self._own.get(proposal.disaster_id)
        if own is None:
            return "my source is silent; I abstain"
        content = proposal.content
        informs = [Message(**m) for m in content.get("informs", [])]
        revision = int(content.get("revision", 1))
        earlier: Optional[Mapping[str, Any]] = None
        early = False
        if revision > 1:
            previous = str(content.get("previous", ""))
            earlier = self.follows(proposal.disaster_id, revision, previous) if self.follows else None
            if not earlier:
                return "this review does not follow a valid earlier attestation of the same disaster"
            if self.rules is None or self.clock is None:
                return "I have no rules or clock to judge a review with"
            # The rhythm, judged with my own clock and my own rules. One review may come sooner:
            # the first, from the two instruments only (review.is_early). I work out myself
            # whether this is it, from the readings in the proposal, never from what it claims.
            now = self.clock()
            hazards = {str(m.content.get("hazard", "")) for m in informs}
            early = (not content.get("approval") and len(hazards) == 1 and review.is_early(
                revision, int(earlier["date"]), now, {m.content.get("role"): 1 for m in informs},
                next(iter(hazards)), self.rules))
            late = review.timing_problem(revision, int(earlier["date"]), int(earlier["started"]), now,
                                         self.rules, early)
            if late:
                return late
        seen = set()
        for m in informs:
            if int(m.content.get("rev", 1)) != revision:
                return f"INFORM of {m.sender} was made for another stage of this disaster"
            if m.performative != "INFORM" or m.disaster_id != proposal.disaster_id:
                return "proposal carries a message that is not an INFORM for this disaster"
            if m.sender not in self.committee or m.sender in seen:
                return f"INFORM from an unknown or repeated sender: {m.sender}"
            if not m.authentic(self.committee[m.sender]):
                return f"INFORM of {m.sender} has an invalid signature"
            if m.content.get("role") != self.roles[m.sender]:
                return f"{m.sender} reported under a role that is not its own"
            seen.add(m.sender)
        mine = next((m for m in informs if m.sender == self.name), None)
        if mine is None or mine.signature != own.signature:
            return "my own reading is missing or was altered"
        included = {m.sender: m.signature for m in informs}
        for sender, signature in sorted(self._heard.get(proposal.disaster_id, {}).items()):
            if included.get(sender) != signature:
                return f"the proposal leaves out or alters the reading published by {sender}"
        if content.get("rules_hash") != self.rules_hash:
            return "proposal was made under a different rules file"
        if content.get("evidence") != evidence_hash(informs):
            return "evidence hash does not match the INFORM set"

        readings = {m.content["role"]: m.content["subscores"] for m in informs}
        decision: Optional[review.Decision] = None
        if earlier:
            # A review: the agent takes the decision again by itself, from the scores the ledger
            # holds and the readings in front of it. It signs only the decision the rules give.
            lifted = self._lifted(content.get("approval"), proposal.disaster_id, revision, readings)
            if content.get("approval") and not lifted:
                return "the decision cited is not the hold council's decision to lift this hold on these readings"
            decision = (review.decide_early(earlier["scores"], readings, self.weights, self.rules) if early
                        else review.decide(earlier["scores"], readings, self.weights, self.rules, lifted))
            if early and decision.outcome != review.TOP_UP:
                return review.EARLY_NEEDS_A_RISE
            if decision.outcome == review.HOLD:
                return f"hold for the council: {decision.reason}"
            if content.get("outcome") != decision.outcome:
                return "the proposed decision is not the one the rules give"
            recomputed = decision.scores
        else:
            recomputed = fusion.zone_scores(readings, self.weights)
        proposed = {z: float(s) for z, s in content.get("scores", {}).items()}
        if set(recomputed) != set(proposed) or any(
                abs(recomputed[z] - proposed[z]) > SCORE_TOLERANCE for z in recomputed):
            return "proposed scores are not the fusion of the published readings"
        problem = self._transaction_problem(proposal, tx, proposed)
        if problem:
            return problem

        mine_scores = own.content["subscores"]
        if decision is not None:
            if decision.outcome == review.NO_CHANGE:
                return ""  # nothing new is paid: there is nothing for my source to vouch for
            proposed = {z: proposed[z] for z in decision.raised}  # only what this review adds
        payable = {z: s for z, s in proposed.items() if s >= fusion.TRIGGER}
        if not payable:
            return "no zone reaches the trigger"
        for zone, score in sorted(payable.items()):
            reading = mine_scores.get(zone)
            if reading is None or reading < fusion.TRIGGER:
                shown = "no reading" if reading is None else f"{reading:g}"
                return f"my source does not support a payout in {zone} ({shown}, trigger {fusion.TRIGGER})"
        for zone, score in sorted(proposed.items()):
            reading = mine_scores.get(zone)
            if reading is not None and abs(reading - score) > DISSENT_TOLERANCE:
                return f"my source contradicts the fused score in {zone} ({reading:g} against {score:g})"
        return ""


VOLATILE = {"Sequence", "Fee", "LastLedgerSequence", "LastUpdateTime", "SigningPubKey", "NetworkID"}
MAX_FEE_DROPS = 5000


def _stable_fields(tx: Transaction) -> Dict[str, Any]:
    return {k: v for k, v in tx.to_xrpl().items() if k not in VOLATILE}


def _tx_scores(tx: Transaction) -> Dict[str, int]:
    """Scores carried by the transaction, in tenths of a point (see fusion.ledger_units)."""
    from app.oracle.attest import asset_to_zone  # local import: attest imports this module

    out = {}
    for entry in tx.to_xrpl()["PriceDataSeries"]:
        data = entry["PriceData"]
        raw = data["AssetPrice"]
        value = int(raw, 16) if isinstance(raw, str) else int(raw)
        if int(data.get("Scale", 0)) != fusion.LEDGER_SCALE:
            return {}
        out[asset_to_zone(data["BaseAsset"])] = value
    return out


def _signing_digest(tx: Transaction, wallet: Wallet) -> str:
    """What exactly this agent signed, for the public message log."""
    return hashlib.sha256(bytes.fromhex(encode_for_multisigning(tx.to_xrpl(), wallet.address))).hexdigest()

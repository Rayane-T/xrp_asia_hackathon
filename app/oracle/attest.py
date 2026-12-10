"""On-chain disaster attestation by a 2-of-3 committee.

OracleCommittee is an XRPL account whose master key is disabled and whose
SignerList holds the three agent keys with quorum 2. No single agent, and not even
the holder of the committee's own seed, can declare a disaster.

The attestation is an OracleSet (XLS-47): one PriceData entry per zone, with
BaseAsset = zone code, QuoteAsset = DMG, AssetPrice = score x 10 with Scale 1
(the node refuses an explicit Scale of 0). A memo carries the
disaster id, hazard, rules hash and the hash of the evidence bundle.

HoldCouncil is a second account of the same kind, for the one question the rules leave to
people: what to do with a review that was held (see council.py). Its signer list holds the
parties named in rules.yaml, with the quorum published there, and its master key is disabled
too. A council decision is a multisigned transaction from that account whose memo names the
disaster, the review, the digest of the readings and the outcome. A review that runs under
such a decision cites its hash, so the ledger shows who lifted the hold, and the ledger
itself refused anything signed by too few parties.
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from xrpl.core.binarycodec import encode
from xrpl.models.requests import AccountInfo, AccountObjects
from xrpl.models.transactions import AccountSet, AccountSetAsfFlag, OracleSet, SignerEntry, SignerListSet
from xrpl.models.transactions.oracle_set import PriceData
from xrpl.models.transactions.transaction import Transaction
from xrpl.transaction import autofill, multisign, sign
from xrpl.wallet import Wallet

from app import xrpl_client as xc
from app.oracle import council, fusion, review
from app.oracle.agents import Message, OracleAgent, evidence_hash
from app.secrets_store import KeyStore

AGENTS = ("AgentA", "AgentB", "AgentC")  # primary, confirm, reports
AGENT_ROLE = dict(zip(AGENTS, fusion.ROLES))
QUORUM = 2
MAX_ZONES = 10
LSF_DISABLE_MASTER = 0x00100000
COUNCIL = "HoldCouncil"  # the account the parties' decisions on held reviews are published from
ORACLE_DOCUMENT_ID = 1


def _hex(text: str) -> str:
    return text.encode().hex().upper()


def zone_to_asset(zone: str) -> str:
    return xc.currency_hex(zone) if len(zone) != 3 else zone


def asset_to_zone(asset: str) -> str:
    if len(asset) == 40:
        return bytes.fromhex(asset).rstrip(b"\x00").decode()
    return asset


def _price(entry: Mapping[str, Any]) -> float:
    raw = entry["AssetPrice"]
    value = int(raw, 16) if isinstance(raw, str) else int(raw)
    return value / (10 ** int(entry.get("Scale", 0)))


def setup_committee(ks: KeyStore) -> None:
    """Idempotent: agent keys, signer list with quorum 2, then master key disabled."""
    committee = ks.wallet("OracleCommittee")
    for name in AGENTS:
        if not ks.has(name):
            ks.put(name, Wallet.create())  # signer keys need no funded account
    objects = xc.client().request(
        AccountObjects(account=committee.address, type="signer_list", ledger_index="validated")
    ).result.get("account_objects", [])
    flags = xc.client().request(
        AccountInfo(account=committee.address, ledger_index="validated")).result["account_data"]["Flags"]
    if not objects:
        if flags & LSF_DISABLE_MASTER:
            raise RuntimeError("committee has no signer list and a disabled master key")
        xc.submit(
            SignerListSet(
                account=committee.address,
                signer_quorum=QUORUM,
                signer_entries=[SignerEntry(account=ks.address(n), signer_weight=1) for n in AGENTS],
            ),
            committee,
        )
    if not flags & LSF_DISABLE_MASTER:
        xc.submit(AccountSet(account=committee.address, set_flag=AccountSetAsfFlag.ASF_DISABLE_MASTER),
                  committee)


# ---------------------------------------------------------------- the hold council on the ledger
def setup_council(ks: KeyStore, rules: Mapping[str, Any]) -> None:
    """Idempotent: a key per party, the signer list with the published quorum, master key disabled."""
    parties, quorum, _ = council.config(rules)
    account = ks.wallet(COUNCIL)
    for party in parties:
        if not ks.has(party.account):
            ks.put(party.account, Wallet.create())  # a signing key needs no funded account
    wanted = sorted((ks.address(p.account), 1) for p in parties)
    objects = xc.client().request(
        AccountObjects(account=account.address, type="signer_list", ledger_index="validated")
    ).result.get("account_objects", [])
    flags = xc.client().request(
        AccountInfo(account=account.address, ledger_index="validated")).result["account_data"]["Flags"]
    current = (sorted((e["SignerEntry"]["Account"], int(e["SignerEntry"]["SignerWeight"]))
                      for e in objects[0]["SignerEntries"]), int(objects[0]["SignerQuorum"])) if objects else None
    if current != (wanted, quorum):
        if flags & LSF_DISABLE_MASTER:
            # Deliberate: once set up, nobody holding the account's own key can change who decides.
            raise RuntimeError("the hold council on the ledger does not match rules.yaml, and its master key "
                               "is disabled: its members must change the signer list by their own multisignature")
        xc.submit(SignerListSet(account=account.address, signer_quorum=quorum,
                                signer_entries=[SignerEntry(account=a, signer_weight=w) for a, w in wanted]),
                  account)
    if not flags & LSF_DISABLE_MASTER:
        xc.submit(AccountSet(account=account.address, set_flag=AccountSetAsfFlag.ASF_DISABLE_MASTER), account)


def decision_memo(disaster_id: str, revision: int, digest: str, outcome: str, transcript: str) -> Dict[str, Any]:
    """What the parties sign: this disaster, this review, exactly these readings, this outcome,
    having read this debate."""
    return {"d": disaster_id, "rev": int(revision), "dg": digest, "co": outcome, "tr": transcript}


def prepare_ballot(disaster_id: str, revision: int, digest: str, transcript: str,
                   options: Sequence[str], rules: Mapping[str, Any]) -> Dict[str, Any]:
    """One unsigned decision per outcome on the table, all with the same sequence number: the
    ledger can apply one of them and never a second, so a hold gets exactly one decision.

    The transactions carry no LastLedgerSequence. People take hours to sign, not seconds."""
    _, quorum, _ = council.config(rules)
    address = KeyStore().address(COUNCIL)
    ballot: Dict[str, Any] = {"options": {}}
    for outcome in options:
        if outcome not in council.OUTCOMES:
            raise ValueError(f"not a council outcome: {outcome}")
        tx = AccountSet(account=address, memos=[xc.memo(decision_memo(disaster_id, revision, digest, outcome,
                                                                      transcript))])
        filled = autofill(tx, xc.client(), quorum).to_xrpl()  # fee for a multisignature of `quorum`
        filled.pop("LastLedgerSequence", None)
        filled["SigningPubKey"] = ""
        ballot["options"][outcome] = filled
        ballot["sequence"] = int(filled["Sequence"])
    return ballot


def council_sequence() -> int:
    """The next sequence number of the council account: a ballot prepared for an older one is void."""
    return int(xc.client().request(AccountInfo(account=KeyStore().address(COUNCIL), ledger_index="current"))
               .result["account_data"]["Sequence"])


def sign_decision(tx_json: Mapping[str, Any], wallet: Wallet) -> Dict[str, Any]:
    """One party's signature on one decision. Returns its Signer entry, to be combined later."""
    signed = sign(Transaction.from_xrpl(dict(tx_json)), wallet, multisign=True)
    return signed.to_xrpl()["Signers"][0]


def submit_decision(tx_json: Mapping[str, Any], signers: Sequence[Mapping[str, Any]]) -> str:
    """Combine the parties' signatures and put the decision on the ledger. Returns its hash.
    The ledger refuses it unless the signatures reach the council's quorum."""
    return xc.submit_blob(combine_decision(tx_json, signers))


def combine_decision(tx_json: Mapping[str, Any], signers: Sequence[Mapping[str, Any]]) -> str:
    """The decision with the parties' signatures on it, as the blob the ledger receives."""
    tx = Transaction.from_xrpl(dict(tx_json))
    signed = [Transaction.from_xrpl({**dict(tx_json), "Signers": [dict(s)]}) for s in signers]
    return encode(multisign(tx, signed).to_xrpl())


def read_council_decision(tx_hash: str, rules: Mapping[str, Any]) -> Dict[str, Any]:
    """Load a council decision from the ledger and refuse anything that is not one.

    The oracle agents lift a hold only on what this function returns: a validated transaction
    from the council account, signed by at least the published number of its members."""
    parties, quorum, _ = council.config(rules)
    ks = KeyStore()
    result = xc.tx_lookup(tx_hash)
    tx = result.get("tx_json", result)
    if not result.get("validated"):
        raise PermissionError("council decision is not in a validated ledger")
    if result.get("meta", {}).get("TransactionResult") != "tesSUCCESS":
        raise PermissionError("council decision transaction did not succeed")
    if tx.get("TransactionType") != "AccountSet" or tx.get("Account") != ks.address(COUNCIL):
        raise PermissionError("not a decision of the hold council account")
    members = {ks.address(p.account): p.name for p in parties}
    signed_by = {s["Signer"]["Account"] for s in tx.get("Signers", [])}
    if len(signed_by & set(members)) < quorum:
        raise PermissionError(f"fewer than {quorum} council members signed")
    memos = [m for m in xc.decode_memos(tx) if "co" in m]
    if not memos or memos[0]["co"] not in council.OUTCOMES:
        raise PermissionError("the transaction carries no council decision")
    memo = memos[0]
    return {"hash": tx_hash, "disaster_id": str(memo["d"]), "revision": int(memo["rev"]),
            "digest": str(memo["dg"]), "outcome": str(memo["co"]), "transcript": str(memo.get("tr", "")),
            "signers": sorted(members[a] for a in signed_by & set(members))}


def _council_decision(rules: Optional[Mapping[str, Any]], tx_hash: str) -> Optional[Dict[str, Any]]:
    """What each agent reads on the ledger before it lifts a hold, or None."""
    try:
        return read_council_decision(tx_hash, rules) if rules else None
    except Exception:
        return None


def build(committee: str, disaster_id: str, hazard: str, scores: Mapping[str, float],
          rules_hash: str, evidence: str, simulated: bool, revision: int = 1, previous: str = "",
          outcome: str = "", approval: Optional[Mapping[str, Any]] = None) -> OracleSet:
    """The canonical attestation every agent is asked to sign.

    A disaster is attested in stages. Revision 1 is the fast one (instruments, minutes
    after the event). A later revision, made when ground reports are in, names the hash
    of the attestation it follows, so the history of a disaster is a chain on the ledger.
    A review that runs under a decision of the hold council cites that decision's transaction,
    so anyone can check from the ledger who lifted the hold and that enough parties signed.
    """
    if revision < 1 or (revision > 1) != bool(previous):
        raise ValueError("a revision after the first names the attestation it follows, the first names none")
    if not 0 < len(scores) <= MAX_ZONES:
        raise ValueError(f"an attestation carries 1 to {MAX_ZONES} zones")
    series = [
        PriceData(base_asset=zone_to_asset(zone), quote_asset="DMG", asset_price=fusion.ledger_units(score),
                  scale=fusion.LEDGER_SCALE)
        for zone, score in sorted(scores.items())
    ]
    return OracleSet(
        account=committee,
        oracle_document_id=ORACLE_DOCUMENT_ID,
        provider=_hex("relief-committee"),
        asset_class=_hex("damage"),
        last_update_time=int(time.time()),
        price_data_series=series,
        memos=[xc.memo({"d": disaster_id, "hz": hazard, "rules": rules_hash, "ev": evidence,
                        "sim": int(simulated),
                        **({"rev": revision, "prev": previous, "out": outcome} if revision > 1 else {}),
                        **({"ap": approval_memo(approval)} if approval else {})})],
    )


def approval_memo(approval: Mapping[str, Any]) -> Dict[str, str]:
    """What a review says about the council decision it runs under: where to find it on the ledger."""
    return {"tx": str(approval["tx"])}


def make_agents(ks: KeyStore, weights: Mapping[str, float], rules_hash: str,
                rules: Optional[Mapping[str, Any]] = None) -> List[OracleAgent]:
    committee = {name: ks.address(name) for name in AGENTS}
    return [OracleAgent(name, AGENT_ROLE[name], ks.wallet(name), committee, AGENT_ROLE, weights, rules_hash,
                        ks.address("OracleCommittee"), follows=_follows, rules=rules,
                        council=lambda tx_hash: _council_decision(rules, tx_hash), clock=xc.ledger_time)
            for name in AGENTS]


MAX_CHAIN = 64


def _follows(disaster_id: str, revision: int, previous: str) -> Optional[Dict[str, Any]]:
    """What each agent reads on the ledger before signing a review: the attestation this one
    claims to follow exists, is valid, is for this disaster and is the one just before. It
    then walks the chain back to the first attestation to learn when the disaster started.
    Returns {'scores', 'date', 'started'} or None."""
    try:
        earlier = read_attestation(previous)
        if earlier["disaster_id"] != disaster_id or earlier["revision"] != revision - 1:
            return None
        root = earlier
        for _ in range(MAX_CHAIN):
            if root["revision"] == 1:
                break
            parent = read_attestation(root["previous"])
            if parent["disaster_id"] != disaster_id or parent["revision"] != root["revision"] - 1:
                return None
            root = parent
        else:
            return None
    except Exception:
        return None
    return {"scores": earlier["scores"], "date": earlier["date"], "started": root["date"]}


def attest(disaster_id: str, hazard: str, readings: Mapping[str, Mapping[str, float]],
           weights: Mapping[str, float], rules_hash: str, simulated: bool,
           tamper: Optional[Callable[[Dict[str, float]], Dict[str, float]]] = None,
           revision: int = 1, previous: str = "", rules: Optional[Mapping[str, Any]] = None,
           approval: Optional[Mapping[str, Any]] = None, block: int = 0,
           basis: Optional[Mapping[str, Mapping[str, Any]]] = None) -> Dict[str, Any]:
    """Run the two-round protocol (see app/oracle/agents.py) and submit if two agents accept.

    readings: role -> {zone: sub-score}. A role that is absent is a silent source.
    tamper:   test and demo hook that plays a dishonest coordinator by changing the
              fused scores before proposing. Honest agents must refuse.
    approval: {'tx': hash} of the hold council's decision this review runs under. It is read
              from the ledger here, and again by every agent before it signs.
    basis:    role -> what that source's reading was made from, signed with the reading (the
              reports source names the ground reports it counted, see field.digest).
    Every message is returned, and stored when a database is configured.
    """
    ks = KeyStore()
    committee = ks.address("OracleCommittee")
    agents = make_agents(ks, weights, rules_hash, rules)
    log: List[Message] = []

    # Round 1: each agent publishes what its own source says.
    informs = [m for m in (a.inform(disaster_id, hazard, readings.get(a.role), revision, (basis or {}).get(a.role))
                           for a in agents) if m]
    log.extend(informs)
    for agent in agents:  # broadcast: everyone hears every reading before any proposal
        for message in informs:
            agent.hear(message)
    published = {m.content["role"]: m.content["subscores"] for m in informs}
    outcome: Dict[str, Any] = {"attested": False, "scores": {}, "signers": [], "refusals": {},
                               "revision": revision, "block": block}
    decision: Optional[review.Decision] = None
    if revision > 1:
        # A review of an attested disaster: decide from the scores the ledger holds.
        if rules is None:
            raise ValueError("a review needs the rules")
        earlier = _follows(disaster_id, revision, previous)
        if earlier is None:
            outcome.update(decision="refused", reason="the attestation to follow is not valid for this disaster")
            return _finish(outcome, log)
        early = approval is None and review.is_early(revision, earlier["date"], xc.ledger_time(), published,
                                                      hazard, rules)
        late = review.timing_problem(revision, earlier["date"], earlier["started"], xc.ledger_time(), rules, early)
        if late:
            outcome.update(decision="refused", reason=late)
            log.append(Message(disaster_id, "PROPOSE", "Coordinator", {
                "outcome": "refused", "reason": late, "revision": revision, "previous": previous, "scores": {}}))
            return _finish(outcome, log)
        mode = ""
        if approval is not None:
            lifted = _council_decision(rules, str(approval.get("tx", "")))
            if (lifted is None or lifted["outcome"] not in review.LIFTS or lifted["disaster_id"] != disaster_id
                    or lifted["revision"] != revision or lifted["digest"] != review.readings_digest(published)):
                outcome.update(decision="refused", reason="the council decision cited does not lift a hold on "
                                                          "this review and these readings")
                return _finish(outcome, log)
            mode = lifted["outcome"]
            approval = {"tx": lifted["hash"]}
        decision = (review.decide_early(earlier["scores"], published, weights, rules) if early
                    else review.decide(earlier["scores"], published, weights, rules, approved=mode))
        if early and decision.outcome != review.TOP_UP:
            # Nothing goes on the ledger: the one early review of this disaster is still to come.
            outcome.update(decision="refused", reason=review.EARLY_NEEDS_A_RISE)
            return _finish(outcome, log)
        outcome.update(early=early)
        outcome.update(decision=decision.outcome, reason=decision.reason, raised=decision.raised)
        scores = dict(decision.scores)
    else:
        scores = fusion.zone_scores(published, weights)
    if tamper:
        scores = tamper(dict(scores))
    outcome["scores"] = scores
    if decision is not None and decision.outcome == review.HOLD:
        # Nothing to sign. The hold is recorded with the readings it is about, for the council.
        log.append(Message(disaster_id, "PROPOSE", "Coordinator", {
            "outcome": review.HOLD, "reason": decision.reason, "revision": revision, "previous": previous,
            "scores": scores, "informs": [m.to_dict() for m in informs]}))
        return _finish(outcome, log)
    if decision is None and not any(s >= fusion.TRIGGER for s in scores.values()):
        outcome["reason"] = "no zone reached the trigger"
        return _finish(outcome, log)

    # Round 2: one proposal, checked independently by every agent.
    evidence = evidence_hash(informs)
    verdict = decision.outcome if decision else ""
    tx = autofill(build(committee, disaster_id, hazard, scores, rules_hash, evidence, simulated,
                        revision, previous, verdict, approval),
                  xc.client(), QUORUM)
    proposal = Message(disaster_id, "PROPOSE", "Coordinator", {
        "scores": scores, "rules_hash": rules_hash, "evidence": evidence, "simulated": simulated,
        **({"revision": revision, "previous": previous, "outcome": verdict, "reason": decision.reason,
            **({"approval": dict(approval)} if approval else {})} if decision else {}),
        "informs": [m.to_dict() for m in informs]})
    log.append(proposal)
    signed = []
    for agent in agents:
        reply, signed_tx = agent.evaluate(proposal, tx)
        log.append(reply)
        if signed_tx is not None:
            signed.append(signed_tx)
            outcome["signers"].append(agent.name)
        else:
            outcome["refusals"][agent.name] = reply.content["reason"]
    if len(signed) < QUORUM:
        outcome["reason"] = "fewer than two agents accepted"
        return _finish(outcome, log)
    # The fee was set for exactly QUORUM signatures, and each extra signature raises the
    # required fee: submit the first QUORUM, the others stay in the message log.
    result = xc.submit_signed(multisign(tx, signed[:QUORUM]))
    outcome.update(attested=True, hash=result["hash"])
    return _finish(outcome, log)


def _finish(outcome: Dict[str, Any], log: List[Message]) -> Dict[str, Any]:
    outcome["messages"] = [m.to_dict() for m in log]
    try:
        from app import db
        from app.config import get_settings

        if get_settings().database_url:
            with db.connect() as conn:
                # Each review keeps its own block of step numbers, so every earlier round stays on record.
                for seq, m in enumerate(log, start=100 * int(outcome.get("block", 0))):
                    conn.execute(
                        "INSERT INTO oracle_messages (disaster_id, seq, performative, sender, content, signature) "
                        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                        (m.disaster_id, seq, m.performative, m.sender, json.dumps(m.content), m.signature))
    except Exception:  # the log is for transparency; it must never block an attestation
        pass
    return outcome


def read_attestation(tx_hash: str) -> Dict[str, Any]:
    """Load an attestation from the ledger and refuse anything that is not one.

    The disbursement engine acts only on what this function returns, so money
    follows a validated, multisigned transaction from the committee account and
    nothing else, not an API call and not a database row.
    """
    ks = KeyStore()
    result = xc.tx_lookup(tx_hash)
    tx = result.get("tx_json", result)
    if not result.get("validated"):
        raise PermissionError("attestation is not in a validated ledger")
    if result.get("meta", {}).get("TransactionResult") != "tesSUCCESS":
        raise PermissionError("attestation transaction did not succeed")
    if tx.get("TransactionType") != "OracleSet":
        raise PermissionError("not an OracleSet transaction")
    if tx.get("Account") != ks.address("OracleCommittee"):
        raise PermissionError("not signed for the oracle committee account")
    allowed = {ks.address(n) for n in AGENTS}
    signed_by = {s["Signer"]["Account"] for s in tx.get("Signers", [])}
    if len(signed_by & allowed) < QUORUM:
        raise PermissionError("fewer than two committee agents signed")
    memos = xc.decode_memos(tx)
    if not memos:
        raise PermissionError("attestation has no relief memo")
    scores = {
        asset_to_zone(p["PriceData"]["BaseAsset"]): _price(p["PriceData"])
        for p in tx["PriceDataSeries"]
    }
    memo = memos[0]
    return {"hash": tx_hash, "disaster_id": memo["d"], "hazard": memo["hz"], "rules_hash": memo["rules"],
            "evidence": memo["ev"], "simulated": bool(memo.get("sim")), "scores": scores,
            "revision": int(memo.get("rev", 1)), "previous": str(memo.get("prev", "")),
            "outcome": str(memo.get("out", "")), "approved": "ap" in memo,
            "approval": str((memo.get("ap") or {}).get("tx", "")), "date": int(tx.get("date") or result.get("date") or 0),
            "signers": sorted(ks.name_of(a) or a for a in signed_by)}

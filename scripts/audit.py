"""Independent audit from the ledger alone.

Anyone can run this: it needs no database, no key and no access to the operator's
machine. Its only inputs are

  * the public rule file (rules.yaml),
  * a file of public addresses (which accounts are the donor layers, the oracle
    committee and its agents, the hold council and its members, the token issuer),
  * a public XRPL node.

It re-reads every escrow the donor layers created and checks, for each one, that the
operator followed the published rules:

  A. the escrow names a damage attestation that exists in a validated ledger,
     was signed by at least two committee agents, and used this rule file; a review
     (ground reports, hours or days later) follows a valid earlier one;
  B. the zone's attested score really gives the tier the escrow claims, and a top-up
     is paid only by a review that raised the tier of that zone;
  C. the donor layer was allowed to pay there and at that tier; the amount is within
     what the rules can produce; one household never holds more than the layer's cap
     across overlapping grants, is never paid twice for one disaster, and is not paid
     in full by two disasters that overlap (together they stay within what the highest
     tier among them can give);
  D. the expiry (CancelAfter) matches the layer's published window;
  E. no token left a donor account by any road other than an escrow or the pool vault
     (direct payments, offers, checks, another vault: all flagged);
  G. the community layer, funded by private people, locked no more than it was given;
     each of its escrows is for a household of a ward an attested disaster paid; an escrow
     that cites a gift goes where the gift said, and the escrows of one gift never add up
     to more than it; one household never holds more than the cap of gifts for one disaster;
  R. the attestation was made under the same version of the rules as the file given;
  S. the reviews of each disaster form one chain back to its first attestation: every
     review follows the one before, no sooner than the published rhythm, before the
     closing date and within the maximum number; no review lowers a score; the decision
     it states (no change, top up) is the one its scores give; a jump of several tiers
     cites a decision of the hold council to approve in full; every decision a review
     cites is a transaction of the council account, made for that disaster and that
     review, and signed by at least the published number of council members. The
     committee account did nothing but attest, and the council account nothing but decide.

It then reports what happened to the money: released, returned to the donor, or
still locked.

What it cannot see: the readings behind a score (only their hash is on the ledger; the
signed readings are in the operator's public message log), whether the person behind a wallet was correctly identified (that
check is off-chain), and whether the registry itself is honest. It proves the operator
followed the published rules, not that the rules or the registry are right.

    python scripts/audit.py --addresses addresses.local.json
    python scripts/audit.py --export          # operator only: writes the addresses file

This file deliberately imports nothing from app/ for the audit itself.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import yaml
from xrpl.clients import JsonRpcClient
from xrpl.models.requests import GenericRequest

ROOT = Path(__file__).resolve().parent.parent
MEMO_TYPE = "relief/v1"
QUORUM = 2
DONOR_MAY_SEND = {"EscrowCreate", "EscrowCancel", "EscrowFinish", "VaultDeposit", "VaultWithdraw", "Batch",
                  "TrustSet", "AccountSet", "TicketCreate", "SignerListSet", "Payment"}
WINDOW_SLACK = 30  # seconds between building an escrow and the ledger closing it
ENDPOINTS = {"devnet": "https://s.devnet.rippletest.net:51234", "local": "http://127.0.0.1:5005"}


# ------------------------------------------------------------------ ledger access
class Ledger:
    def __init__(self, url: str) -> None:
        self.client = JsonRpcClient(url)

    def call(self, method: str, **params: Any) -> Dict[str, Any]:
        response = self.client.request(GenericRequest(method=method, **params))
        if not response.is_successful():
            raise RuntimeError(f"{method}: {response.result.get('error')}")
        return response.result

    def transactions(self, account: str) -> Iterator[Dict[str, Any]]:
        """Every validated transaction that touched the account, oldest first."""
        marker = None
        while True:
            params = {"account": account, "forward": True, "limit": 200, "api_version": 2}
            if marker:
                params["marker"] = marker
            page = self.call("account_tx", **params)
            for entry in page["transactions"]:
                if entry.get("validated"):
                    tx = dict(entry["tx_json"])
                    tx["hash"] = entry["hash"]
                    tx["meta"] = entry["meta"]
                    yield tx
            marker = page.get("marker")
            if not marker:
                return

    def tx(self, tx_hash: str) -> Optional[Dict[str, Any]]:
        try:
            result = self.call("tx", transaction=tx_hash, api_version=2)
        except RuntimeError:
            return None
        if not result.get("validated"):
            return None
        tx = dict(result["tx_json"])
        tx["hash"] = result["hash"]
        tx["meta"] = result["meta"]
        return tx

    def close_time(self) -> int:
        return int(self.call("ledger", ledger_index="validated")["ledger"]["close_time"])


def memo_of(tx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for wrapper in tx.get("Memos", []):
        m = wrapper.get("Memo", {})
        try:
            if bytes.fromhex(m.get("MemoType", "")).decode() == MEMO_TYPE:
                return json.loads(bytes.fromhex(m["MemoData"]).decode())
        except (ValueError, KeyError):
            continue
    return None


def succeeded(tx: Dict[str, Any]) -> bool:
    return tx["meta"].get("TransactionResult") == "tesSUCCESS"


# ------------------------------------------------------------------ rules, re-implemented
def tier_for(score: float, rules: Dict[str, Any]) -> int:
    best = 0
    for row in sorted(rules["tiers"], key=lambda r: r["min"]):
        if score >= row["min"]:
            best = int(row["tier"])
    return best


def allowed_zone(layer: Dict[str, Any], zone: str) -> bool:
    where = layer.get("where", {})
    if where.get("any"):
        return True
    if "prefecture" in where:
        return zone.startswith(str(where["prefecture"]) + "-")
    if "country" in where:
        return zone.startswith(str(where["country"]) + "-")
    return False


def largest_grant(layer: Dict[str, Any], tier: int, rules: Dict[str, Any], need_score: Any = None) -> Decimal:
    """The most the rules can give one household from this layer at this tier.

    An escrow's memo carries the need score its amount was computed with ("n"): the grant is
    then held to the factor the rules give that score. Without it, to the highest factor."""
    multiplier = next((Decimal(str(r["multiplier"])) for r in rules["tiers"] if int(r["tier"]) == tier), Decimal(0))
    steps = sorted(rules.get("needs", {}).get("factor", []), key=lambda row: row[0])
    need = max((Decimal(str(row[1])) for row in steps), default=Decimal(1))
    if isinstance(need_score, (int, float)) and not isinstance(need_score, bool):
        need = next((Decimal(str(f)) for minimum, f in reversed(steps) if need_score >= minimum), Decimal(1))
    top = (Decimal(str(layer["base_grant"])) * multiplier * Decimal(str(rules["household_factor"]["max_factor"]))
           * (1 + Decimal(str(rules.get("repeat_topup", 0)))) * need)
    return min(top, Decimal(str(layer["household_cap"])))


def need_problem(memo: Dict[str, Any], rules: Dict[str, Any]) -> str:
    """Is the need score in the memo ("n") the one the rules give the conditions it lists ("nc")?

    The score is a baseline (from the household's size and history, which the ledger does not
    show) plus the published points of each condition. So the listed conditions fix the score
    to within the baseline's own range, and a score outside it was not computed by the rules."""
    if "nc" not in memo:
        return ""  # an escrow from before conditions were listed
    cfg = rules.get("needs", {})
    listed, base = cfg.get("conditions", {}), cfg.get("baseline", {})
    codes = [c for c in str(memo["nc"]).split(",") if c]
    unknown = sorted(c for c in codes if c not in listed)
    if unknown or len(set(codes)) != len(codes):
        return f"lists conditions the rules do not have, or one twice ({', '.join(unknown) or memo['nc']})"
    need = memo.get("n")
    if not isinstance(need, (int, float)) or isinstance(need, bool):
        return "lists conditions but carries no need score"
    points = sum(float(listed[c]["points"]) for c in codes)
    low = float(base.get("base", 0)) + points
    high = low + max(float(base.get("lives_alone", 0)), float(base.get("large_household", 0))) + float(
        base.get("hit_before", 0))
    low, high = min(max(low, 0.0), 100.0), min(max(high, 0.0), 100.0)
    if not low - 0.05 <= need <= high + 0.05:
        return f"need score {need:g} is not what the rules give its conditions ({low:g} to {high:g})"
    return ""


def window_seconds(layer: Dict[str, Any], rules: Dict[str, Any]) -> int:
    window = layer["window"]
    return int(window["demo_seconds"]) if rules.get("demo_time_scale") else int(window["real_days"]) * 86400


def zone_of(asset: str) -> str:
    return bytes.fromhex(asset).rstrip(b"\x00").decode() if len(asset) == 40 else asset


def read_attestation(ledger: Ledger, tx_hash: str, addresses: Dict[str, Any]) -> Dict[str, Any]:
    """Returns {'problem': str} or the attested content."""
    tx = ledger.tx(tx_hash)
    if tx is None:
        return {"problem": "no such validated transaction"}
    return parse_attestation(tx, addresses)


def parse_attestation(tx: Dict[str, Any], addresses: Dict[str, Any]) -> Dict[str, Any]:
    if not succeeded(tx) or tx.get("TransactionType") != "OracleSet":
        return {"problem": "not a successful OracleSet"}
    if tx.get("Account") != addresses["oracle_committee"]:
        return {"problem": "not from the oracle committee account"}
    signers = {s["Signer"]["Account"] for s in tx.get("Signers", [])}
    if len(signers & set(addresses["oracle_agents"])) < QUORUM:
        return {"problem": "fewer than two committee agents signed"}
    memo = memo_of(tx)
    if memo is None:
        return {"problem": "no relief memo"}
    scores = {}
    for item in tx["PriceDataSeries"]:
        data = item["PriceData"]
        raw = data["AssetPrice"]
        value = int(raw, 16) if isinstance(raw, str) else int(raw)
        scores[zone_of(data["BaseAsset"])] = value / 10 ** int(data.get("Scale", 0))
    return {"disaster": memo.get("d"), "hazard": memo.get("hz"), "rules": memo.get("rules"),
            "scores": scores, "signers": sorted(signers),
            "revision": int(memo.get("rev", 1)), "previous": str(memo.get("prev", "")),
            "outcome": str(memo.get("out", "")), "approval": ({"tx": str(memo["ap"].get("tx", "")) if isinstance(memo["ap"], dict) else ""}
                                                         if memo.get("ap") else None), "date": int(tx.get("date", 0))}


def seconds(setting: Dict[str, Any], rules: Dict[str, Any]) -> int:
    if rules.get("demo_time_scale"):
        return int(setting["demo_seconds"])
    return int(setting.get("real_hours", 0)) * 3600 + int(setting.get("real_days", 0)) * 86400


COUNCIL_OUTCOMES = ("approve", "partial", "set_aside")


def parse_decision(tx: Dict[str, Any], rules: Dict[str, Any], addresses: Dict[str, Any]) -> Dict[str, Any]:
    """A decision of the hold council, re-read from the ledger. Returns {'problem': str} or its content."""
    cfg = rules.get("oracle", {}).get("review", {}).get("council")
    if not cfg:
        return {"problem": "the rules name no hold council"}
    if not succeeded(tx) or tx.get("TransactionType") != "AccountSet":
        return {"problem": "not a successful decision transaction"}
    if tx.get("Account") != addresses.get("hold_council"):
        return {"problem": "not from the hold council account"}
    members = {address: name for name, address in addresses.get("council_members", {}).items()}
    named = {str(m["name"]) for m in cfg["members"]}
    signers = sorted(members[s["Signer"]["Account"]] for s in tx.get("Signers", [])
                     if members.get(s["Signer"]["Account"]) in named)
    if len(set(signers)) < int(cfg["quorum"]):
        return {"problem": f"signed by {len(set(signers))} council members, the rules ask for {cfg['quorum']}"}
    memo = memo_of(tx)
    if memo is None or memo.get("co") not in COUNCIL_OUTCOMES:
        return {"problem": "carries no council decision"}
    return {"disaster": memo.get("d"), "revision": int(memo.get("rev", 0)), "outcome": memo["co"],
            "digest": str(memo.get("dg", "")), "signers": signers, "date": int(tx.get("date", 0))}


def approval_problem(att: Dict[str, Any], decisions: Dict[str, Dict[str, Any]]) -> str:
    """Why the council decision a review cites does not cover it, or ''."""
    cited = str((att.get("approval") or {}).get("tx", ""))
    decision = decisions.get(cited)
    if decision is None:
        return "cites a council decision that is not a transaction of the hold council account"
    if "problem" in decision:
        return f"cites a council decision that is not valid: {decision['problem']}"
    if decision["disaster"] != att["disaster"] or decision["revision"] != att["revision"]:
        return "cites a council decision made for another disaster or another review"
    if decision["outcome"] not in ("approve", "partial"):
        return "cites a council decision that set the reports aside"
    return ""


def raised_zones(att: Dict[str, Any], earlier: Dict[str, Any], rules: Dict[str, Any]) -> Dict[str, tuple]:
    return {zone: (tier_for(earlier["scores"].get(zone, 0), rules), tier_for(score, rules))
            for zone, score in att["scores"].items()
            if tier_for(score, rules) > tier_for(earlier["scores"].get(zone, 0), rules)}


def check_chain(attestations: Dict[str, Dict[str, Any]], rules: Dict[str, Any], rules_hash: str,
                addresses: Dict[str, Any], decisions: Optional[Dict[str, Dict[str, Any]]] = None) -> List[Dict[str, str]]:
    """Check S: every review, paid or not, against the one before it and the first of its disaster."""
    cfg = rules.get("oracle", {}).get("review")
    decisions = decisions or {}
    findings = []
    followers: Dict[tuple, List[str]] = defaultdict(list)
    for tx_hash, att in sorted(attestations.items()):
        if "problem" in att or att["revision"] == 1 or att["rules"] != rules_hash:
            continue

        def flag(what: str) -> None:
            findings.append({"check": "S", "where": tx_hash,
                             "what": f"{att['disaster']} review {att['revision'] - 1}: {what}"})

        earlier = attestations.get(att["previous"])
        if (earlier is None or "problem" in earlier or earlier["disaster"] != att["disaster"]
                or earlier["revision"] != att["revision"] - 1):
            flag("does not follow a valid earlier attestation of this disaster")
            continue
        followers[(att["disaster"], att["previous"])].append(tx_hash)
        root = earlier
        while root["revision"] > 1 and root["previous"] in attestations and "problem" not in attestations[root["previous"]]:
            root = attestations[root["previous"]]
        if root["revision"] != 1:
            flag("its chain does not reach the first attestation")
        lowered = [z for z, score in earlier["scores"].items() if att["scores"].get(z, -1) < score]
        if lowered:
            flag(f"lowers or drops a score already attested ({', '.join(sorted(lowered))})")
        raised = raised_zones(att, earlier, rules)
        if att["outcome"] == "no_change" and raised:
            flag("says no change but raises a tier")
        elif att["outcome"] == "top_up" and not raised:
            flag("says top up but raises no tier")
        elif att["outcome"] not in ("no_change", "top_up"):
            flag(f"states no known decision ({att['outcome'] or 'none'})")
        lifted = ""
        if att["approval"]:
            problem = approval_problem(att, decisions)
            if problem:
                flag(problem)
            else:
                lifted = decisions[att["approval"]["tx"]]["outcome"]
        if cfg:
            if att["revision"] - 1 > int(cfg["max_reviews"]):
                flag(f"is beyond the {cfg['max_reviews']} reviews a disaster may have")
            if att["date"] and earlier["date"] and att["date"] - earlier["date"] < seconds(cfg["every"], rules):
                # The rules allow one review ahead of the rhythm (oracle.review.early_rise): the first
                # of a disaster with an official source, and only to raise a tier, by no more than
                # max_tiers. That it was made from the two instruments alone is what the agents
                # checked before signing; the ledger shows the rest.
                ahead = cfg.get("early_rise")
                allowed = bool(ahead and att["revision"] == 2 and att["outcome"] == "top_up" and not att["approval"]
                               and rules.get("hazards", {}).get(att["hazard"], {}).get("official")
                               and raised and all(b - a <= int(ahead["max_tiers"]) for a, b in raised.values()))
                if not allowed:
                    flag(f"came {att['date'] - earlier['date']} s after the one before, sooner than the published rhythm")
            if att["date"] and root["date"] and att["date"] - root["date"] > seconds(cfg["close_after"], rules) + WINDOW_SLACK:
                flag("came after the disaster's closing date")
            jumps = [z for z, (a, b) in raised.items() if b - a >= int(cfg["hold_tier_jump"])]
            if jumps and lifted != "approve":
                flag(f"raises {', '.join(sorted(jumps))} by {cfg['hold_tier_jump']} tiers or more without a "
                     + ("council decision to approve in full" if not lifted
                        else "council decision to approve in full: the council allowed one tier"))
    for (disaster, _), hashes in sorted(followers.items()):
        if len(hashes) > 1:
            findings.append({"check": "S", "where": hashes[1],
                             "what": f"{disaster}: two reviews follow the same attestation"})
    return findings


# ------------------------------------------------------------------ the audit
def outflow_problem(tx: Dict[str, Any], issuer: str, addresses: Dict[str, Any]) -> str:
    """Check E: why a transaction sent by a layer account is not part of the relief flow, or ''."""
    kind = tx["TransactionType"]
    if kind not in DONOR_MAY_SEND:
        return f"sent a {kind}, which is not part of the relief flow"
    if kind == "Payment":
        delivered = tx["meta"].get("delivered_amount", tx.get("DeliverMax"))
        spent = tx.get("SendMax")
        if isinstance(delivered, dict) and delivered.get("issuer") == issuer:
            return f"sent {delivered['value']} tokens by direct payment"
        if isinstance(spent, dict) and spent.get("issuer") == issuer:
            return "spent tokens in a cross-currency payment"
    if kind == "VaultDeposit" and addresses.get("vault_id") and tx.get("VaultID") != addresses["vault_id"]:
        return "deposited into a vault that is not the relief pool"
    return ""


def audit_community(ledger: Ledger, rules: Dict[str, Any], addresses: Dict[str, Any], now: int,
                    attestations: Dict[str, Dict[str, Any]], findings: List[Dict[str, str]]) -> Dict[str, Any]:
    """Check G: the layer funded by private people (rules.yaml, community).

    Its money comes from gifts, payments anyone may send, and leaves only as escrows for
    households of a ward that an attested disaster paid. Never more is locked than was given;
    an escrow that cites a gift goes where that gift said and the escrows of one gift never
    add up to more than it; one household never holds more than the cap for one disaster.
    """
    cfg, address, issuer = rules["community"], addresses["community"], addresses["issuer"]
    cap = Decimal(str(cfg["household_cap"]))
    gifts: Dict[str, Dict[str, Any]] = {}
    escrows: Dict[int, Dict[str, Any]] = {}
    closed: Dict[int, str] = {}
    received = locked = Decimal(0)

    def value_of(tx: Dict[str, Any]) -> Decimal:
        amount = tx["Amount"]
        return Decimal(amount["value"]) if isinstance(amount, dict) and amount.get("issuer") == issuer else Decimal(0)

    for tx in ledger.transactions(address):
        if not succeeded(tx):
            continue
        kind = tx["TransactionType"]
        if kind == "Payment" and tx.get("Destination") == address and tx["Account"] != address:
            delivered = tx["meta"].get("delivered_amount")
            if isinstance(delivered, dict) and delivered.get("issuer") == issuer:
                memo = memo_of(tx) or {}
                gifts[tx["hash"]] = {"amount": Decimal(delivered["value"]), "d": memo.get("d"), "z": memo.get("z"),
                                     "shared": Decimal(0)}
                received += Decimal(delivered["value"])
        elif kind == "EscrowCreate" and tx["Account"] == address:
            escrows[tx.get("TicketSequence") or tx["Sequence"]] = tx
            locked += value_of(tx)
            if locked > received:
                findings.append({"check": "G", "where": tx["hash"],
                                 "what": f"COMMUNITY: {locked} locked or paid out of {received} given"})
        elif kind in ("EscrowFinish", "EscrowCancel") and tx.get("Owner") == address:
            closed[tx["OfferSequence"]] = "released" if kind == "EscrowFinish" else "returned"
            if kind == "EscrowCancel" and tx["OfferSequence"] in escrows:
                locked -= value_of(escrows[tx["OfferSequence"]])  # back in the layer, free to be shared again
        elif tx["Account"] == address:
            what = outflow_problem(tx, issuer, addresses)
            if what:
                findings.append({"check": "E", "where": tx["hash"], "what": f"COMMUNITY {what}"})

    totals = defaultdict(Decimal)
    counts = defaultdict(int)
    held: Dict[tuple, Decimal] = defaultdict(Decimal)  # (disaster, household hash) -> not returned
    paid_for: set = set()
    for sequence, tx in sorted(escrows.items()):
        value = value_of(tx)
        if not value:
            continue  # not a relief token escrow
        state = closed.get(sequence) or ("expired, not yet returned" if tx["CancelAfter"] <= now else "locked")
        totals[state] += value
        counts[state] += 1

        def flag(check: str, what: str) -> None:
            findings.append({"check": check, "where": tx["hash"], "what": f"COMMUNITY: {what}"})

        drift = tx["CancelAfter"] - int(tx["date"]) - window_seconds(cfg, rules)
        if not -WINDOW_SLACK <= drift <= WINDOW_SLACK:
            flag("D", f"expiry is {drift:+d} s away from the published window")
        if "Condition" not in tx:
            flag("D", "escrow has no release condition")
        memo = memo_of(tx)
        if memo is None:
            flag("A", "escrow without a relief memo")
            continue
        if memo.get("l") != "COMMUNITY":
            flag("G", f"memo names layer {memo.get('l')}")
        att_hash = str(memo.get("att", ""))
        if att_hash not in attestations:
            attestations[att_hash] = read_attestation(ledger, att_hash, addresses)
        att = attestations[att_hash]
        if "problem" in att:
            flag("A", f"attestation {att_hash[:10]}: {att['problem']}")
            continue
        if att["disaster"] != memo.get("d"):
            flag("A", "attestation is for another disaster")
        score = att["scores"].get(memo.get("z"))
        tier = tier_for(score, rules) if score is not None else 0
        if tier < 1:
            flag("G", f"zone {memo.get('z')} was not paid by this disaster")
        elif tier != memo.get("t"):
            flag("B", f"score {score:g} gives tier {tier}, the escrow claims tier {memo.get('t')}")
        if "g" in memo:
            gift = gifts.get(str(memo["g"]))
            if gift is None:
                flag("G", "cites a gift that is not a payment to the community account")
            else:
                if gift["d"] != memo.get("d") or gift["z"] not in (None, memo.get("z")):
                    flag("G", f"gift was given for {gift['d']} {gift['z'] or ''}, the escrow is for "
                              f"{memo.get('d')} {memo.get('z')}")
                gift["shared"] += value
                if gift["shared"] > gift["amount"]:
                    flag("G", f"escrows of one gift add up to {gift['shared']}, the gift was {gift['amount']}")
        household = str(memo.get("h"))
        stage = (memo.get("d"), household, memo.get("tr"))
        if stage in paid_for:
            flag("G", "second escrow for the same household, disaster and gift")
        paid_for.add(stage)
        if state != "returned":
            held[(memo.get("d"), household)] += value
            if held[(memo.get("d"), household)] > cap:
                flag("G", f"household holds {held[(memo.get('d'), household)]} of gifts for one disaster, cap {cap}")
    return {"address": address, "escrows": sum(counts.values()),
            "by_state": {s: {"count": counts[s], "amount": str(totals[s])} for s in sorted(counts)},
            "gifts": {"count": len(gifts), "amount": str(received)}}


def audit(ledger: Ledger, rules: Dict[str, Any], rules_hash: str, addresses: Dict[str, Any]) -> Dict[str, Any]:
    now = ledger.close_time()
    attestations: Dict[str, Dict[str, Any]] = {}
    findings: List[Dict[str, str]] = []
    layers_report = {}
    layer_by_account = {cfg["account"]: name for name, cfg in rules["donors"].items()}
    issuer = addresses["issuer"]

    # Everything the committee account ever did: each attestation and each review, paid or not.
    for tx in ledger.transactions(addresses["oracle_committee"]):
        if not succeeded(tx) or tx.get("Account") != addresses["oracle_committee"]:
            continue
        if tx["TransactionType"] == "OracleSet":
            attestations[tx["hash"]] = parse_attestation(tx, addresses)
            if "problem" in attestations[tx["hash"]]:
                findings.append({"check": "S", "where": tx["hash"],
                                 "what": f"committee published an oracle entry that is not an attestation: "
                                         f"{attestations[tx['hash']]['problem']}"})
        elif tx["TransactionType"] not in ("SignerListSet", "AccountSet"):
            findings.append({"check": "S", "where": tx["hash"],
                             "what": f"committee account sent a {tx['TransactionType']}"})

    # Everything the hold council account ever did: its decisions on held reviews, lifted or not.
    decisions: Dict[str, Dict[str, Any]] = {}
    if addresses.get("hold_council"):
        for tx in ledger.transactions(addresses["hold_council"]):
            if not succeeded(tx) or tx.get("Account") != addresses["hold_council"]:
                continue
            if tx["TransactionType"] == "AccountSet" and memo_of(tx) is not None:
                decisions[tx["hash"]] = parse_decision(tx, rules, addresses)
                if "problem" in decisions[tx["hash"]]:
                    findings.append({"check": "S", "where": tx["hash"],
                                     "what": f"hold council decision is not valid: {decisions[tx['hash']]['problem']}"})
            elif tx["TransactionType"] not in ("SignerListSet", "AccountSet"):
                findings.append({"check": "S", "where": tx["hash"],
                                 "what": f"hold council account sent a {tx['TransactionType']}"})

    for account_name, address in sorted(addresses["donors"].items()):
        layer_name = layer_by_account.get(account_name)
        if layer_name is None:
            findings.append({"check": "setup", "where": account_name, "what": "donor account is not in rules.yaml"})
            continue
        layer = rules["donors"][layer_name]
        escrows: Dict[int, Dict[str, Any]] = {}
        closed: Dict[int, str] = {}
        for tx in ledger.transactions(address):
            if not succeeded(tx):
                continue
            kind = tx["TransactionType"]
            if kind == "EscrowCreate" and tx["Account"] == address:
                sequence = tx.get("TicketSequence") or tx["Sequence"]
                escrows[sequence] = tx
            elif kind in ("EscrowFinish", "EscrowCancel") and tx.get("Owner") == address:
                closed[tx["OfferSequence"]] = "released" if kind == "EscrowFinish" else "returned"
            elif tx["Account"] == address:
                what = outflow_problem(tx, issuer, addresses)
                if what:
                    findings.append({"check": "E", "where": tx["hash"], "what": f"{layer_name} {what}"})

        totals = defaultdict(Decimal)
        counts = defaultdict(int)
        per_household: Dict[str, List[Dict[str, Any]]] = defaultdict(list)  # household hash -> earlier escrows
        paid_for: set = set()  # (disaster, household hash, stage)
        granted: Dict[tuple, Decimal] = defaultdict(Decimal)  # (disaster, household hash) -> total over stages
        for sequence, tx in sorted(escrows.items()):
            amount = tx["Amount"]
            if not isinstance(amount, dict) or amount.get("issuer") != issuer:
                continue  # not a relief token escrow
            value = Decimal(amount["value"])
            state = closed.get(sequence) or ("expired, not yet returned" if tx["CancelAfter"] <= now else "locked")
            totals[state] += value
            counts[state] += 1

            def flag(check: str, what: str) -> None:
                findings.append({"check": check, "where": tx["hash"], "what": f"{layer_name}: {what}"})

            # The expiry and the condition need nothing but the escrow itself: always checked.
            created_at = int(tx["date"])
            drift = tx["CancelAfter"] - created_at - window_seconds(layer, rules)
            if not -WINDOW_SLACK <= drift <= WINDOW_SLACK:
                flag("D", f"expiry is {drift:+d} s away from the published window")
            if "Condition" not in tx:
                flag("D", "escrow has no release condition")
            memo = memo_of(tx)
            if memo is None:
                flag("A", "escrow without a relief memo")
                continue
            if memo.get("l") != layer_name:
                flag("C", f"memo names layer {memo.get('l')}")
            att_hash = str(memo.get("att", ""))
            if att_hash not in attestations:
                attestations[att_hash] = read_attestation(ledger, att_hash, addresses)
            att = attestations[att_hash]
            if "problem" in att:
                flag("A", f"attestation {att_hash[:10]}: {att['problem']}")
                continue
            if att["disaster"] != memo.get("d"):
                flag("A", "attestation is for another disaster")
            tranche = int(memo.get("tr", 1))
            if att["revision"] != tranche:
                flag("B", f"escrow of stage {tranche} cites the attestation of stage {att['revision']}")
            if att["revision"] > 1:
                # A later stage must follow, on the ledger, a valid attestation of the same disaster.
                if att["previous"] not in attestations:
                    attestations[att["previous"]] = read_attestation(ledger, att["previous"], addresses)
                earlier = attestations[att["previous"]]
                if ("problem" in earlier or earlier["disaster"] != att["disaster"]
                        or earlier["revision"] != att["revision"] - 1):
                    flag("A", "revised attestation does not follow a valid earlier one for this disaster")
                elif memo.get("z") not in raised_zones(att, earlier, rules):
                    flag("B", f"top-up in {memo.get('z')}, a zone whose tier this review did not raise")
            if att["rules"] != rules_hash:
                flag("R", "attestation was made under another version of the rules (audit with that version)")
            score = att["scores"].get(memo.get("z"))
            if score is None:
                flag("B", f"zone {memo.get('z')} is not in the attestation")
                continue
            tier = tier_for(score, rules)
            if tier != memo.get("t"):
                flag("B", f"score {score:g} gives tier {tier}, the escrow claims tier {memo.get('t')}")
            if tier < int(layer["min_tier"]):
                flag("C", f"tier {tier} is below the layer's minimum {layer['min_tier']}")
            if not allowed_zone(layer, str(memo.get("z"))):
                flag("C", f"zone {memo.get('z')} is outside the layer's area")
            if value > largest_grant(layer, tier, rules, memo.get('n')):
                flag("C", f"amount {value} is more than the rules can give at tier {tier} "
                          f"({largest_grant(layer, tier, rules, memo.get('n'))})")
            wrong = need_problem(memo, rules)
            if wrong:
                flag("C", wrong)
            floor = layer.get("who", {}).get("min_need")
            if floor is not None and not (isinstance(memo.get("n"), (int, float)) and memo["n"] >= floor):
                flag("C", f"paid on a need score of {memo.get('n')}, this layer asks for {floor}")
            household = str(memo.get("h"))
            if (memo.get("d"), household, tranche) in paid_for:
                flag("C", "second escrow for the same household, disaster and stage")
            paid_for.add((memo.get("d"), household, tranche))
            # Across the stages of one disaster a household never gets more than the latest tier allows.
            granted[(memo.get("d"), household)] += value
            if granted[(memo.get("d"), household)] > largest_grant(layer, tier, rules, memo.get('n')):
                flag("C", f"stages add up to {granted[(memo.get('d'), household)]}, more than tier {tier} allows")
            # Grants whose spending windows overlap, whatever the disaster: never more than the cap,
            # and never two disasters paid in full. Together they stay within what the highest of
            # their tiers can give one household.
            current = [e for e in per_household[household] if e["until"] > int(tx["date"])]
            running = sum(e["value"] for e in current) + value
            if running > Decimal(str(layer["household_cap"])):
                flag("C", f"household holds {running} across overlapping grants, cap {layer['household_cap']}")
            highest = max([tier] + [e["tier"] for e in current])
            if {e["disaster"] for e in current} - {memo.get("d")} and running > largest_grant(layer, highest, rules, memo.get('n')):
                flag("C", f"household holds {running} across overlapping disasters, more than tier {highest} "
                          f"allows ({largest_grant(layer, highest, rules, memo.get('n'))}): a disaster was paid twice")
            per_household[household].append({"value": value, "until": tx["CancelAfter"], "tier": tier,
                                             "disaster": memo.get("d")})

        layers_report[layer_name] = {
            "address": address, "escrows": sum(counts.values()),
            "by_state": {s: {"count": counts[s], "amount": str(totals[s])} for s in sorted(counts)},
        }

    if rules.get("community") and addresses.get("community"):
        layers_report["COMMUNITY"] = audit_community(ledger, rules, addresses, now, attestations, findings)

    findings.extend(check_chain(attestations, rules, rules_hash, addresses, decisions))
    good = {h: a for h, a in attestations.items() if "problem" not in a}
    return {
        "rules_hash": rules_hash, "ledger_close_time": now, "layers": layers_report,
        "attestations": [{"hash": h, "disaster": a["disaster"], "hazard": a["hazard"], "signers": a["signers"],
                          "zones": a["scores"], "revision": a["revision"], "outcome": a["outcome"],
                          "approved_by_council": bool(a["approval"]),
                          "council_decision": str((a["approval"] or {}).get("tx", "")), "date": a["date"],
                          "current_rules": a["rules"] == rules_hash}
                         for h, a in sorted(good.items(), key=lambda kv: (str(kv[1]["disaster"]), kv[1]["revision"]))],
        "council_decisions": [{"hash": h, **d} for h, d in sorted(decisions.items(), key=lambda kv: kv[1].get("date", 0))
                              if "problem" not in d],
        "findings": findings,
    }


# ------------------------------------------------------------------ command line
def export_addresses(path: Path) -> None:
    """Operator side: write the public addresses. Reads addresses only, never a seed."""
    sys.path.insert(0, str(ROOT))
    from app.secrets_store import KeyStore

    ks = KeyStore()
    ks.require("Issuer", "OracleCommittee", "AgentA", "AgentB", "AgentC", "HoldCouncil")
    rules = yaml.safe_load((ROOT / "rules.yaml").read_text())
    data = {
        "issuer": ks.address("Issuer"),
        "oracle_committee": ks.address("OracleCommittee"),
        "oracle_agents": [ks.address(n) for n in ("AgentA", "AgentB", "AgentC")],
        "donors": {cfg["account"]: ks.address(cfg["account"]) for cfg in rules["donors"].values()},
        **({"community": ks.address(rules["community"]["account"])}
           if rules.get("community") and ks.has(rules["community"]["account"]) else {}),
        "vault_id": ks.meta("vault_id") or "",
        "hold_council": ks.address("HoldCouncil"),
        "council_members": {m["name"]: ks.address(m["account"])
                            for m in rules["oracle"]["review"]["council"]["members"]},
    }
    path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    print(f"wrote {path} (public addresses only)")


def print_report(report: Dict[str, Any]) -> None:
    print(f"rules.yaml sha256 {report['rules_hash'][:16]}…")
    shown = [a for a in report["attestations"] if a["current_rules"]]
    print(f"\n{len(shown)} attestation(s) and review(s) by the committee under these rules")
    for a in shown:
        zones = ", ".join(f"{z} {s:g}" for z, s in sorted(a["zones"].items()))
        stage = "first" if a["revision"] == 1 else f"review {a['revision'] - 1}"
        decision = {"": "payment", "top_up": "top up", "no_change": "no change"}.get(a["outcome"], a["outcome"])
        if a["approved_by_council"]:
            decision += " (council decision)"
        print(f"  {a['disaster']:<22} {stage:<10} {decision:<26} {len(a['signers'])} agents   {zones}")
    if report.get("council_decisions"):
        print(f"\n{len(report['council_decisions'])} decision(s) of the hold council on held reviews")
        for d in report["council_decisions"]:
            print(f"  {d['disaster']:<22} review {d['revision'] - 1:<3} {d['outcome']:<10} signed by {', '.join(d['signers'])}")
    print("\nWhere the money went (token units)")
    for name, layer in report["layers"].items():
        print(f"  {name} {layer['address']}: {layer['escrows']} escrows")
        for state, row in layer["by_state"].items():
            print(f"      {state:<26} {row['count']:>5}   {Decimal(row['amount']):>14,.2f}")
        if "gifts" in layer:
            print(f"      {'given by private people':<26} {layer['gifts']['count']:>5}   "
                  f"{Decimal(layer['gifts']['amount']):>14,.2f}")
    findings = report["findings"]
    print(f"\n{len(findings)} finding(s)")
    by_check = defaultdict(list)
    for f in findings:
        by_check[f["check"]].append(f)
    for check in sorted(by_check):
        rows = by_check[check]
        print(f"  check {check}: {len(rows)}")
        for f in rows[:5]:
            print(f"      {f['where'][:16]}…  {f['what']}")
        if len(rows) > 5:
            print(f"      … and {len(rows) - 5} more (use --json for all)")
    checked = sum(layer["escrows"] for layer in report["layers"].values())
    if findings:
        print("\nRESULT: the ledger does NOT match the published rules")
    elif checked == 0:
        print("\nRESULT: nothing to audit yet. The donor accounts have created no escrow on this network.")
    else:
        print(f"\nRESULT: {checked} escrows checked, the ledger matches the published rules")


def default_network() -> str:
    """XRPL_NETWORK from the environment, else from the operator's .env if there is one, else devnet."""
    if os.environ.get("XRPL_NETWORK"):
        return os.environ["XRPL_NETWORK"]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("XRPL_NETWORK="):
                return line.split("=", 1)[1].strip() or "devnet"
    return "devnet"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--network", default=default_network(), choices=sorted(ENDPOINTS))
    parser.add_argument("--rpc", help="node URL (overrides --network)")
    parser.add_argument("--addresses", help="public addresses file (default addresses.<network>.json)")
    parser.add_argument("--rules", default=str(ROOT / "rules.yaml"))
    parser.add_argument("--export", action="store_true", help="operator: write the addresses file and stop")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args()

    addresses_path = Path(args.addresses or ROOT / f"addresses.{args.network}.json")
    if args.export:
        export_addresses(addresses_path)
        return 0
    if not addresses_path.exists():
        raise SystemExit(f"{addresses_path.name} not found. The operator creates it with:  "
                         "python scripts/audit.py --export")
    addresses = json.loads(addresses_path.read_text())
    rules_bytes = Path(args.rules).read_bytes()
    report = audit(Ledger(args.rpc or ENDPOINTS[args.network]), yaml.safe_load(rules_bytes),
                   hashlib.sha256(rules_bytes).hexdigest(), addresses)
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print_report(report)
    if report["findings"]:
        return 1
    return 0 if any(layer["escrows"] for layer in report["layers"].values()) else 2  # 2: nothing to audit


if __name__ == "__main__":
    sys.exit(main())

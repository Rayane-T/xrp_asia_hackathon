"""Fraud pre-check: runs before any escrow exists. Rule-based, no ML.

`evaluate` is a pure function so the rules can be unit-tested and recomputed.
Outcome per household: pass, hold (coordinator review) or reject.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, Iterable, List, Mapping, Set, Tuple

from app import db

Result = Tuple[str, int, List[str]]  # outcome, score, reasons


def evaluate(households: Iterable[Mapping[str, Any]], denylist: Set[str], rules: Mapping) -> Dict[int, Result]:
    cfg = rules["fraud"]
    rows = sorted(households, key=lambda h: h["id"])
    by_nid, by_address, by_wallet = defaultdict(list), defaultdict(list), defaultdict(list)
    for h in rows:
        by_nid[h["national_id_hash"]].append(h["id"])
        by_address[(h["zone_code"], h["address"])].append(h["id"])
        if h.get("wallet_address"):
            by_wallet[h["wallet_address"]].append(h["id"])

    out: Dict[int, Result] = {}
    for h in rows:
        score, reasons = 0, []
        if by_nid[h["national_id_hash"]][0] != h["id"]:
            score += 100
            reasons.append("duplicate_identity")  # the first registration stands, later ones do not
        if h.get("wallet_address") and h["wallet_address"] in denylist:
            score += 100
            reasons.append("wallet_on_denylist")
        if h.get("wallet_address") and len(by_wallet[h["wallet_address"]]) > 1:
            score += 60
            reasons.append("shared_wallet")
        if len(by_address[(h["zone_code"], h["address"])]) > int(cfg["max_households_per_address"]):
            score += 60
            reasons.append("address_stacking")
        if score >= int(cfg["reject_score"]):
            outcome = "reject"
        elif score >= int(cfg["hold_score"]):
            outcome = "hold"
        else:
            outcome = "pass"
        out[h["id"]] = (outcome, score, reasons)
    return out


def denylist() -> Set[str]:
    return {r["wallet"] for r in db.query(
        "SELECT DISTINCT wallet FROM fraud_events WHERE stage = 'posthoc' AND rule = 'confirmed' "
        "AND wallet IS NOT NULL")}  # only what the coordinator confirmed; a scan flag alone denies nobody


def apply(rules: Mapping) -> Dict[str, int]:
    """Evaluate the whole registry and record every decision that is not a pass.

    Only 'active' households are downgraded; a coordinator's manual decision on a
    held household is never overwritten.
    """
    rows = db.query("SELECT * FROM households ORDER BY id")
    results = evaluate(rows, denylist(), rules)
    status = {"pass": "active", "hold": "hold", "reject": "rejected"}
    counts = {"pass": 0, "hold": 0, "reject": 0}
    with db.connect() as conn:
        for h in rows:
            outcome, score, reasons = results[h["id"]]
            counts[outcome] += 1
            if outcome == "pass" or h["status"] != "active":
                continue
            conn.execute("UPDATE households SET status = %s, status_reason = %s WHERE id = %s",
                         (status[outcome], ",".join(reasons), h["id"]))
            conn.execute(
                "INSERT INTO fraud_events (household_id, wallet, stage, rule, score, outcome) "
                "VALUES (%s, %s, 'precheck', %s, %s, %s)",
                (h["id"], h.get("wallet_address"), ",".join(reasons), score, outcome))
    return counts

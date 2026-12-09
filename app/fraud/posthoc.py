"""Post-hoc fraud detection on the public payment graph, and the issuer's response.

After payout, aid moves on a public ledger. This job reads the outgoing RLUSD
payments of paid households and looks for the classic mule pattern: several
beneficiaries forwarding to the same collector within minutes.

Detection only flags. Freezing a trust line and clawing funds back are issuer
powers with real consequences for a possibly innocent person, so they are separate
functions that a coordinator must call explicitly, and every use is recorded.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Dict, List, Mapping

from xrpl.models.requests import AccountTx
from xrpl.models.transactions import Clawback, TrustSet, TrustSetFlag

from app import db, xrpl_client as xc
from app.disburse import pool
from app.secrets_store import KeyStore


def outgoing_payments(address: str, issuer: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Validated, successful RLUSD payments sent by `address`, newest first."""
    result = xc.client().request(AccountTx(account=address, limit=limit, forward=False)).result
    code = xc.currency_hex("RLUSD")
    out = []
    for item in result.get("transactions", []):
        tx = item.get("tx_json") or item.get("tx") or {}
        meta = item.get("meta", {})
        if not item.get("validated") or meta.get("TransactionResult") != "tesSUCCESS":
            continue
        if tx.get("TransactionType") != "Payment" or tx.get("Account") != address:
            continue
        delivered = meta.get("delivered_amount") or tx.get("DeliverMax") or tx.get("Amount")
        if not isinstance(delivered, dict) or delivered.get("currency") != code or delivered.get("issuer") != issuer:
            continue
        out.append({"from": address, "to": tx["Destination"], "amount": Decimal(delivered["value"]),
                    "time": int(tx.get("date") or 0),
                    "hash": item.get("hash") or tx.get("hash")})
    return out


def find_collectors(payments: List[Mapping[str, Any]], min_sources: int, within_seconds: int,
                    known_good: frozenset = frozenset(), min_amount: Decimal = Decimal(0)) -> Dict[str, Dict[str, Any]]:
    """Pure: destinations that received from at least `min_sources` distinct senders in one time window.

    Payments below `min_amount` are ignored: a few cents sent by two accomplices must not
    be enough to frame a wallet, and a coffee is not a forwarded grant.
    """
    by_destination: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for p in payments:
        if p["to"] not in known_good and p["amount"] >= min_amount:
            by_destination[p["to"]].append(p)
    flagged = {}
    for destination, items in by_destination.items():
        items = sorted(items, key=lambda p: p["time"])
        hits: Dict[str, Mapping[str, Any]] = {}
        for i, first in enumerate(items):  # every window that shows the pattern counts, not only the first
            window = [p for p in items[i:] if p["time"] - first["time"] <= within_seconds]
            if len({p["from"] for p in window}) >= min_sources:
                hits.update({p["hash"]: p for p in window})
        if hits:
            flagged[destination] = {"sources": sorted({p["from"] for p in hits.values()}),
                                    "total": sum(p["amount"] for p in hits.values()),
                                    "hashes": sorted(hits)}
    return flagged


def scan(rules: Mapping) -> Dict[str, Dict[str, Any]]:
    """Read the ledger for every paid household and flag suspected collectors for review.

    A flag is a suspicion, not a verdict: nothing is frozen, denied or taken back until
    the coordinator confirms it (see `confirm`). Registered shops and partner
    organisations go in rules.yaml (fraud.posthoc.allowlist) and are never flagged.
    """
    cfg = rules["fraud"]["posthoc"]
    ks = KeyStore()
    issuer = ks.meta("issuer")
    paid = db.query("SELECT DISTINCT h.id, h.wallet_address FROM households h JOIN allocations a "
                    "ON a.household_id = h.id WHERE a.state = 'released'")
    wallet_to_household = {r["wallet_address"]: r["id"] for r in paid}
    payments: List[Dict[str, Any]] = []
    for row in paid:
        payments.extend(outgoing_payments(row["wallet_address"], issuer))
    # Donor accounts, the issuer and other registered households are not collectors.
    known_good = frozenset(ks.address(n) for n in ks.names() if not n.startswith("Collector"))
    known_good = (known_good - frozenset(wallet_to_household)) | frozenset(cfg.get("allowlist") or [])
    flagged = find_collectors(payments, int(cfg["fan_in_min_sources"]), int(cfg["within_seconds"]),
                              known_good, Decimal(str(cfg.get("min_amount", 0))))
    known = {(r["wallet"], r["rule"]) for r in db.query(
        "SELECT wallet, rule FROM fraud_events WHERE stage = 'posthoc'")}
    with db.connect() as conn:
        for collector, info in flagged.items():
            if (collector, "fan_in_collector") not in known:
                conn.execute(
                    "INSERT INTO fraud_events (wallet, stage, rule, score, outcome, detail) "
                    "VALUES (%s, 'posthoc', 'fan_in_collector', 100, 'flag', %s)",
                    (collector, f"{len(info['sources'])} beneficiaries forwarded {info['total']} RLUSD"))
            for source in info["sources"]:  # recorded for the review, not yet denied
                if (source, "forwarded_to_collector") not in known:
                    conn.execute(
                        "INSERT INTO fraud_events (household_id, wallet, stage, rule, score, outcome, detail) "
                        "VALUES (%s, %s, 'posthoc', 'forwarded_to_collector', 100, 'flag', %s)",
                        (wallet_to_household.get(source), source, f"forwarded to {collector}"))
    return flagged


def confirm(collector: str, rules: Mapping) -> Dict[str, Any]:
    """The coordinator's decision on a flagged wallet: freeze it, take back what was forwarded
    to it (never more), and only now put it and its sources on the denylist."""
    if db.one("SELECT 1 AS x FROM fraud_events WHERE wallet = %s AND rule = 'fan_in_collector'",
              (collector,)) is None:
        raise LookupError("this wallet was not flagged by a scan")
    info = scan(rules).get(collector)  # recomputed from the ledger, not taken from our own notes
    if info is None:
        raise LookupError("the ledger no longer shows the pattern for this wallet")
    freeze_hash = freeze(collector)
    taken = clawback(collector, limit=info["total"])
    with db.connect() as conn:
        for wallet in [collector, *info["sources"]]:
            conn.execute("INSERT INTO fraud_events (wallet, stage, rule, score, outcome, detail) "
                         "VALUES (%s, 'posthoc', 'confirmed', 100, 'flag', %s)",
                         (wallet, f"confirmed by the coordinator, collector {collector}"))
    return {"freeze": freeze_hash, "clawback": taken, "sources": info["sources"]}


def freeze(wallet_address: str) -> str:
    """Issuer freezes the trust line: the wallet can no longer send this token."""
    ks = KeyStore()
    issuer = ks.wallet("Issuer")
    result = xc.submit(
        TrustSet(account=issuer.address, flags=TrustSetFlag.TF_SET_FREEZE,
                 limit_amount=xc.rlusd(wallet_address, "0")), issuer)
    _record(wallet_address, "freeze", result["hash"])
    return result["hash"]


def clawback(wallet_address: str, limit: Decimal) -> Dict[str, Any]:
    """Issuer takes back at most `limit` (the amount traced on the ledger), never the
    wallet's own money beyond it. Returns the amount and hash."""
    ks = KeyStore()
    issuer = ks.wallet("Issuer")
    balance = min(pool.loose_balance(wallet_address, issuer.address), Decimal(limit))
    if balance <= 0:
        return {"amount": Decimal(0), "hash": None}
    # In a Clawback the amount's issuer field names the holder being clawed back from.
    result = xc.submit(
        Clawback(account=issuer.address,
                 amount=xc.rlusd(wallet_address, format(balance.normalize(), "f"))), issuer)
    _record(wallet_address, "clawback", result["hash"], f"{balance} RLUSD")
    return {"amount": balance, "hash": result["hash"]}


def _record(wallet: str, action: str, tx_hash: str, detail: str = "") -> None:
    with db.connect() as conn:
        conn.execute("INSERT INTO fraud_events (wallet, stage, rule, score, outcome, detail) "
                     "VALUES (%s, 'posthoc', %s, 100, 'flag', %s)", (wallet, action, f"{detail} {tx_hash}".strip()))
        conn.execute("INSERT INTO notifications (audience, kind, body, tx_hash) VALUES ('coordinator', %s, %s, %s)",
                     (action, f"{action} on {wallet} {detail}".strip(), tx_hash))

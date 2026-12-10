"""Keeper: submits EscrowFinish and EscrowCancel, and returns expired funds to the pool.

The keeper account pays fees and never holds aid funds. It is not trusted with
anything: anyone may submit the same transactions, and the ledger decides where
the money goes (the escrow's Destination, or back to its owner).
"""
from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional

from app import conditions, db, xrpl_client as xc
from app.config import get_settings
from app.disburse import escrow as esc, pool
from app.rules import engine as rules_engine
from app.secrets_store import KeyStore, decrypt

log = logging.getLogger("keeper")
EXPIRY_MARGIN = 2  # seconds of ledger time to wait past CancelAfter before cancelling


def release_household(household_id: int, is_verified: Callable[[dict], bool]) -> List[Dict[str, Any]]:
    """Finish every open, unexpired escrow of one household.

    `is_verified` decides whether the secret may be released for this household.
    It is a required argument on purpose: there is no code path that reveals a
    fulfillment without an explicit identity decision.
    """
    household = db.one("SELECT * FROM households WHERE id = %s", (household_id,))
    if household is None:
        raise LookupError("unknown household")
    if not is_verified(household):
        raise PermissionError("identity not verified: the secret stays locked")
    ks = KeyStore()
    keeper = ks.wallet("Keeper")
    now = xc.ledger_time()
    out = []
    for row in db.query(
        "SELECT * FROM allocations WHERE household_id = %s AND state = 'open' ORDER BY id", (household_id,)
    ):
        if now >= row["cancel_after"]:
            continue  # too late to finish; the sweep will return it to the donor
        preimage = decrypt(row["preimage_enc"])
        try:
            tx_hash = esc.finish(keeper, row["owner_address"], row["escrow_sequence"], row["condition"],
                                 conditions.fulfillment_hex(preimage))
        except xc.TxFailed as exc:
            log.warning("finish of allocation %s refused: %s", row["id"], exc.code)
            continue
        with db.connect() as conn:
            conn.execute("UPDATE allocations SET state = 'released', finish_hash = %s, updated_at = now() "
                         "WHERE id = %s", (tx_hash, row["id"]))
            conn.execute("INSERT INTO notifications (audience, kind, body, tx_hash) VALUES (%s, %s, %s, %s)",
                         (f"donor:{row['layer']}", "released",
                          f"{row['amount']} RLUSD released to a verified household", tx_hash))
            conn.execute("INSERT INTO notifications (audience, kind, body, tx_hash) VALUES (%s, %s, %s, %s)",
                         (f"household:{row['household_id']}", "aid_received",
                          f"{row['amount']} RLUSD from {row['layer']} arrived in your wallet", tx_hash))
        out.append({"allocation": row["id"], "layer": row["layer"], "amount": row["amount"], "hash": tx_hash})
    return out


def sweep() -> List[Dict[str, Any]]:
    """Cancel every expired escrow and put the money back in the pool."""
    ks = KeyStore()
    keeper = ks.wallet("Keeper")
    issuer = ks.meta("issuer")
    vault_id = ks.meta("vault_id") or None
    now = xc.ledger_time()
    out = []
    by_owner: Dict[str, List[dict]] = {}
    for row in db.query(
        "SELECT * FROM allocations WHERE state = 'open' AND cancel_after + %s < %s ORDER BY id",
        (EXPIRY_MARGIN, now),
    ):
        by_owner.setdefault(row["owner_address"], []).append(row)
    for owner, rows in by_owner.items():
        cancelled: List[tuple] = []
        redeposit_hash: Optional[str] = None
        with db.advisory_lock(f"layer:{owner}"):
            for row in rows:
                # Another keeper may have handled this row while we waited for the lock.
                current = db.one("SELECT state FROM allocations WHERE id = %s", (row["id"],))
                if current is None or current["state"] != "open":
                    continue
                # The ledger is the source of truth: check the escrow is still there.
                if esc.lookup(owner, row["escrow_sequence"]) is None:
                    db.execute("UPDATE allocations SET state = 'closed_externally', updated_at = now() "
                               "WHERE id = %s", (row["id"],))
                    continue
                try:
                    cancelled.append((row, esc.cancel(keeper, owner, row["escrow_sequence"])))
                except xc.TxFailed as exc:
                    log.warning("cancel of allocation %s refused: %s", row["id"], exc.code)
            if cancelled:  # one deposit for everything this layer got back
                try:
                    redeposit_hash = _redeposit_loose(ks, owner, issuer, vault_id)
                except Exception:  # the refund is safe in the layer account; reconcile() retries the deposit
                    log.exception("re-deposit for layer %s failed", owner)
        with db.connect() as conn:
            for row, cancel_hash in cancelled:
                conn.execute("UPDATE allocations SET state = 'expired', cancel_hash = %s, redeposit_hash = %s, "
                             "updated_at = now() WHERE id = %s", (cancel_hash, redeposit_hash, row["id"]))
                conn.execute("INSERT INTO notifications (audience, kind, body, tx_hash) VALUES (%s, %s, %s, %s)",
                             (f"donor:{row['layer']}", "expired_returned",
                              f"{row['amount']} RLUSD expired unclaimed and returned to the pool", cancel_hash))
                conn.execute("INSERT INTO notifications (audience, kind, body, tx_hash) VALUES (%s, %s, %s, %s)",
                             (f"household:{row['household_id']}", "aid_expired",
                              f"{row['amount']} RLUSD from {row['layer']} was not claimed in time and went back "
                              f"to the donor", cancel_hash))
                out.append({"allocation": row["id"], "layer": row["layer"], "amount": row["amount"],
                            "cancel_hash": cancel_hash, "redeposit_hash": redeposit_hash})
    return out


def _redeposit_loose(ks: KeyStore, owner: str, issuer: str, vault_id: Optional[str]) -> Optional[str]:
    """Put whatever RLUSD sits loose in a donor layer account back into the vault."""
    layer_name = ks.name_of(owner)
    if not vault_id or not layer_name:
        return None
    amount = pool.loose_balance(owner, issuer)
    if amount <= 0:
        return None
    return pool.deposit(ks.wallet(layer_name), vault_id, issuer, format(amount.normalize(), "f"))


def reconcile() -> List[Dict[str, Any]]:
    """Safety net: no aid money may sit loose in a donor layer account.

    Under the layer's lock nothing is in flight, so anything loose is a refund whose
    deposit was interrupted (a crash, an escrow cancelled by a third party), or money a
    donor has just added to its layer. Either way it belongs in the pool.
    """
    ks = KeyStore()
    issuer, vault_id = ks.meta("issuer"), ks.meta("vault_id") or None
    out = []
    if not vault_id:
        return out
    # Every layer of the rules, so money a donor adds at any time joins the pool even before
    # that layer has funded its first escrow, and every account that ever owned one.
    rules = rules_engine.load_rules(get_settings().rules_path)
    names = [cfg["account"] for cfg in rules["donors"].values()]
    names += [rules["community"]["account"]] if rules.get("community") else []
    owners = {ks.address(name) for name in names if ks.has(name)}
    owners |= {row["owner_address"] for row in db.query("SELECT DISTINCT owner_address FROM allocations")}
    for owner in sorted(owners):
        if pool.loose_balance(owner, issuer) <= 0:
            continue
        with db.advisory_lock(f"layer:{owner}"):
            tx_hash = _redeposit_loose(ks, owner, issuer, vault_id)
        if tx_hash:
            out.append({"owner": owner, "redeposit_hash": tx_hash})
    return out


def resolve_pending(older_than_seconds: int = 120) -> Dict[str, int]:
    """Safety net: an allocation row never stays 'pending'.

    A row is written before its escrow is created. If the process died in between, or a
    ledger call raised, the ledger is asked what really happened: each escrow carries a
    unique condition, so a row whose condition is on the ledger is 'open' (the keeper then
    finishes or cancels it like any other), and a row whose condition is not is 'failed'.
    """
    out = {"opened": 0, "failed": 0}
    owners = db.query(
        "SELECT DISTINCT owner_address FROM allocations WHERE state = 'pending' "
        "AND created_at < now() - make_interval(secs => %s)", (older_than_seconds,))
    for owner_row in owners:
        owner = owner_row["owner_address"]
        with db.advisory_lock(f"layer:{owner}"):  # nothing is in flight for this layer now
            on_ledger = {e.get("Condition"): e for e in esc.open_escrows(owner)}
            rows = db.query(
                "SELECT id, condition FROM allocations WHERE state = 'pending' AND owner_address = %s "
                "AND created_at < now() - make_interval(secs => %s)", (owner, older_than_seconds))
            for row in rows:
                entry = on_ledger.get(row["condition"])
                if entry is None:
                    db.execute("UPDATE allocations SET state = 'failed', failure_reason = 'not_created', "
                               "updated_at = now() WHERE id = %s AND state = 'pending'", (row["id"],))
                    out["failed"] += 1
                    continue
                created = xc.tx_lookup(entry["PreviousTxnID"])
                tx = created.get("tx_json") or created
                sequence = tx.get("TicketSequence") or tx.get("Sequence")
                db.execute("UPDATE allocations SET state = 'open', escrow_sequence = %s, create_hash = %s, "
                           "updated_at = now() WHERE id = %s AND state = 'pending'",
                           (sequence, entry["PreviousTxnID"], row["id"]))
                out["opened"] += 1
    return out


def run_forever(interval: float = 3.0) -> None:
    while True:
        try:
            for item in sweep():
                log.info("expired and returned: %s", item)
            try:  # before reconcile, so a gift's own deposit is the one recorded with it
                from app.disburse import gifts

                for item in gifts.intake():
                    log.info("gift received: %s", item)
            except Exception:
                log.exception("gift intake failed")
            for item in reconcile():
                log.info("loose funds returned to the pool: %s", item)
            settled = resolve_pending()
            if settled["opened"] or settled["failed"]:
                log.info("pending allocations settled from the ledger: %s", settled)
        except Exception:  # keep the keeper alive; a missed tick only delays a refund
            log.exception("keeper tick failed")
        time.sleep(interval)

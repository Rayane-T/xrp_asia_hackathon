"""Fund and create escrows (Batch, XLS-56), as atomically as the network allows.

BATCH_MODE
  atomic  : one all-or-nothing Batch per donor layer:
                VaultWithdraw(total) + up to 7 EscrowCreate
            Money never sits loose in the layer account. Needs a node that accepts
            Vault transactions inside a Batch (rippled gates this behind
            LendingProtocolV1_2; older builds answer temINVALID_INNER_BATCH).
  escrows : VaultWithdraw on its own, then one all-or-nothing Batch of up to 8
            EscrowCreate. If the Batch does not apply, the withdrawn amount is
            re-deposited at once. The money is loose for about one ledger.
  off     : no Batch at all; individual transactions.
  auto    : try atomic, fall back to escrows if the node refuses it.

BATCH_WAVE (escrows mode only; 1 by default, which is the path above, unchanged)
  With N above 1 a layer sends N Batches at a time: one VaultWithdraw for the whole wave,
  awaited, then N Batches with consecutive sequence numbers sent without waiting for one
  another, then one wait for all of them. A Batch that did not make it into a ledger before
  its LastLedgerSequence can never apply, so its escrows are tried once more in the next wave;
  what a wave withdrew and did not lock is re-deposited before the next one starts. The money
  is loose for the time of a wave, not of one ledger. Keep N at 8 or under: a node queues at
  most about ten transactions per account.

In every mode the result is read back from the ledger: an escrow counts as
created only if its ledger object exists.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from decimal import Decimal
from typing import Any, Dict, List, Optional

from xrpl.models.transactions import Batch, BatchFlag
from xrpl.transaction import autofill
from xrpl.wallet import Wallet

from app import xrpl_client as xc
from app.config import get_settings
from app.disburse import escrow as esc
from app.disburse import pool

log = logging.getLogger(__name__)

MAX_INNER = 8
MAX_WAVE = 8  # Batches a layer has in flight at once; a node queues about ten transactions per account
_atomic_supported: Optional[bool] = None  # learned on first use in auto mode


def _chunks(items: List[Any], size: int) -> List[List[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _fmt(amount: Decimal) -> str:
    return format(amount.normalize(), "f")


def _total(specs: List[esc.EscrowSpec]) -> Decimal:
    return sum((s.amount for s in specs), Decimal(0))


def _stamp(group: List[esc.EscrowSpec]) -> List[esc.EscrowSpec]:
    """Start each spending window now, on the ledger's clock, not when the run began."""
    if not any(s.window for s in group):
        return group
    now = xc.ledger_time()
    return [replace(s, cancel_after=now + s.window) if s.window else s for s in group]


def _submit_batch(layer: Wallet, inner: list) -> tuple[str, List[int]]:
    batch = Batch(account=layer.address, flags=BatchFlag.TF_ALL_OR_NOTHING, raw_transactions=inner)
    filled = autofill(batch, xc.client())
    sequences = [raw.sequence for raw in filled.raw_transactions]
    outer = xc.submit_filled(filled, layer)
    return outer["hash"], sequences


def _read_back(layer: str, group: List[esc.EscrowSpec], sequences: List[int], batch_hash: str):
    return [
        {"sequence": seq, "hash": None, "batch_hash": batch_hash, "cancel_after": spec.cancel_after,
         "ok": esc.lookup(layer, seq) is not None}
        for spec, seq in zip(group, sequences)
    ]


def _atomic(layer: Wallet, issuer: str, specs: List[esc.EscrowSpec], vault_id: str):
    results: List[Dict[str, Any]] = []
    for group in _chunks(specs, MAX_INNER - 1):
        group = _stamp(group)
        inner = [pool.withdraw_tx(layer.address, vault_id, issuer, _fmt(_total(group)))]
        inner.extend(esc.create_tx(layer.address, issuer, s) for s in group)
        batch_hash, sequences = _submit_batch(layer, inner)
        results.extend(_read_back(layer.address, group, sequences[1:], batch_hash))
    return results


def _escrows_only(layer: Wallet, issuer: str, specs: List[esc.EscrowSpec], vault_id: Optional[str]):
    results: List[Dict[str, Any]] = []
    for group in _chunks(specs, MAX_INNER):
        if len(group) < 2:  # a Batch needs at least two inner transactions
            results.extend(_unbatched(layer, issuer, group, vault_id))
            continue
        total = _total(group)
        if vault_id:
            xc.submit(pool.withdraw_tx(layer.address, vault_id, issuer, _fmt(total)), layer)
        group = _stamp(group)
        try:
            batch_hash, sequences = _submit_batch(
                layer, [esc.create_tx(layer.address, issuer, s) for s in group]
            )
            group_results = _read_back(layer.address, group, sequences, batch_hash)
        except Exception:
            group_results = [
                {"sequence": None, "hash": None, "batch_hash": None, "ok": False} for _ in group
            ]
        results.extend(group_results)
        if vault_id and not any(r["ok"] for r in group_results):
            # All-or-nothing did not apply: put the money straight back in the pool.
            pool.deposit(layer, vault_id, issuer, _fmt(total))
    return results


def _groups(specs: List[esc.EscrowSpec]) -> List[List[int]]:
    """Positions of the specs, in groups of at most MAX_INNER and never of one alone
    (a Batch needs at least two inner transactions)."""
    groups = _chunks(list(range(len(specs))), MAX_INNER)
    if len(groups) > 1 and len(groups[-1]) == 1:
        groups[-1].insert(0, groups[-2].pop())
    return groups


def _send_wave(layer: Wallet, issuer: str, wave: List[List[esc.EscrowSpec]]) -> List[Optional[Dict[str, Any]]]:
    """Send one Batch per group with consecutive sequences, none awaited. One entry per group:
    what was sent, or None for a group that was not sent because an earlier one was refused."""
    sent: List[Optional[Dict[str, Any]]] = []
    sequence = xc.next_sequence(layer.address)
    for group in wave:
        try:
            batch = Batch(account=layer.address, flags=BatchFlag.TF_ALL_OR_NOTHING, sequence=sequence,
                          raw_transactions=[esc.create_tx(layer.address, issuer, s) for s in group])
            filled = autofill(batch, xc.client())
        except Exception:
            # Not signed, so nothing of this group has left. The sequences after it would not
            # follow on: the rest of the wave waits for the next one.
            break
        item = xc.send_filled(filled, layer)  # from here it is tracked by its hash, whatever the node answered
        item["sequences"] = [raw.sequence for raw in filled.raw_transactions]
        sent.append(item)
        if item["engine_result"] not in ("tesSUCCESS", "terQUEUED"):
            break  # it may still be final either way (settled below); nothing more behind it
        sequence += 1 + len(group)  # the Batch itself, then one sequence per escrow
    return sent + [None] * (len(wave) - len(sent))


def _escrows_waves(layer: Wallet, issuer: str, specs: List[esc.EscrowSpec], vault_id: Optional[str], size: int):
    """Escrows mode, several Batches in flight at once. Same result as _escrows_only."""
    failed = {"sequence": None, "hash": None, "batch_hash": None, "ok": False}
    results: List[Dict[str, Any]] = [dict(failed) for _ in specs]
    queue = [(group, 1) for group in _groups(specs)]  # positions in specs, attempt number
    size = max(1, min(size, MAX_WAVE))
    while queue:
        wave, queue = queue[:size], queue[size:]
        total = sum((_total([specs[i] for i in group]) for group, _ in wave), Decimal(0))
        # One account, one writer, from the withdrawal to the last result: the sequences below
        # are picked by hand.
        with xc.account_lock(layer.address):
            if vault_id:
                try:
                    xc.submit(pool.withdraw_tx(layer.address, vault_id, issuer, _fmt(total)), layer)
                except xc.TxFailed:
                    continue  # refused by the ledger: nothing left the pool, these escrows are not created
            locked = Decimal(0)
            stamped = iter(_stamp([specs[i] for group, _ in wave for i in group]))
            groups = [[next(stamped) for _ in group] for group, _ in wave]
            # An exception from here on leaves the outcome unknown: nothing is guessed and
            # nothing is re-deposited here. The rows stay pending, and the keeper settles each
            # one from the ledger and returns what is loose to the pool.
            sent = _send_wave(layer, issuer, groups)
            final = xc.settle([item for item in sent if item])
            for (positions, attempt), group, item in zip(wave, groups, sent):
                if item is None or final[item["hash"]] is None:
                    # Never sent, or expired without entering a ledger: it cannot apply any
                    # more, so trying again cannot create an escrow twice.
                    if attempt < 2:
                        queue.append((positions, attempt + 1))
                    continue
                read = _read_back(layer.address, group, item["sequences"], item["hash"])
                for position, spec, result in zip(positions, group, read):
                    results[position] = result
                    if result["ok"]:
                        locked += spec.amount
            # Whatever the wave withdrew and did not lock goes straight back to the pool.
            if vault_id and total > locked:
                try:
                    pool.deposit(layer, vault_id, issuer, _fmt(total - locked))
                except Exception:
                    # What was created is known and must not be lost with this deposit. The
                    # money stays loose until the keeper's reconcile() returns it to the pool.
                    log.exception("layer %s: %s not re-deposited after a wave", layer.address, _fmt(total - locked))
    return results


def _unbatched(layer: Wallet, issuer: str, specs: List[esc.EscrowSpec], vault_id: Optional[str]):
    results: List[Dict[str, Any]] = []
    for spec in specs:
        if vault_id:
            xc.submit(pool.withdraw_tx(layer.address, vault_id, issuer, _fmt(spec.amount)), layer)
        spec = _stamp([spec])[0]
        try:
            created = esc.create(layer, issuer, spec)
            results.append({**created, "batch_hash": None, "ok": True, "cancel_after": spec.cancel_after})
        except xc.TxFailed as exc:
            results.append({"sequence": None, "hash": exc.tx_hash, "batch_hash": None, "ok": False})
            if vault_id:
                pool.deposit(layer, vault_id, issuer, _fmt(spec.amount))
    return results


def fund_and_create(
    layer: Wallet,
    issuer: str,
    specs: List[esc.EscrowSpec],
    vault_id: Optional[str],
    mode: str = "auto",
    wave: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Create one escrow per spec, owned by `layer`, funded from the vault if there is one.

    Returns one dict per spec, in order: {'sequence', 'hash', 'batch_hash', 'ok'}.
    """
    global _atomic_supported
    if not specs:
        return []
    wave = get_settings().batch_wave if wave is None else wave
    if mode == "off":
        return _unbatched(layer, issuer, specs, vault_id)
    if mode == "escrows" or not vault_id:
        return _escrows(layer, issuer, specs, vault_id, wave)
    if mode == "atomic":
        return _atomic(layer, issuer, specs, vault_id)
    if mode != "auto":
        raise ValueError(f"unknown BATCH_MODE {mode!r}")
    if _atomic_supported is not False:
        try:
            results = _atomic(layer, issuer, specs, vault_id)
            _atomic_supported = True
            return results
        except Exception as exc:
            if "temINVALID_INNER_BATCH" not in str(exc) or _atomic_supported:
                raise
            _atomic_supported = False
    return _escrows(layer, issuer, specs, vault_id, wave)


def _escrows(layer: Wallet, issuer: str, specs: List[esc.EscrowSpec], vault_id: Optional[str], wave: int):
    if wave > 1 and len(specs) > 1:
        return _escrows_waves(layer, issuer, specs, vault_id, wave)
    return _escrows_only(layer, issuer, specs, vault_id)


def atomic_supported() -> Optional[bool]:
    return _atomic_supported

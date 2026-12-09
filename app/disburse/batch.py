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

In every mode the result is read back from the ledger: an escrow counts as
created only if its ledger object exists.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any, Dict, List, Optional

from xrpl.models.transactions import Batch, BatchFlag
from xrpl.transaction import autofill
from xrpl.wallet import Wallet

from app import xrpl_client as xc
from app.disburse import escrow as esc
from app.disburse import pool

MAX_INNER = 8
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
) -> List[Dict[str, Any]]:
    """Create one escrow per spec, owned by `layer`, funded from the vault if there is one.

    Returns one dict per spec, in order: {'sequence', 'hash', 'batch_hash', 'ok'}.
    """
    global _atomic_supported
    if not specs:
        return []
    if mode == "off":
        return _unbatched(layer, issuer, specs, vault_id)
    if mode == "escrows" or not vault_id:
        return _escrows_only(layer, issuer, specs, vault_id)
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
    return _escrows_only(layer, issuer, specs, vault_id)


def atomic_supported() -> Optional[bool]:
    return _atomic_supported

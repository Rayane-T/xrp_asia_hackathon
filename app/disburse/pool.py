"""Donor pool.

vault mode  : one Single Asset Vault (XLS-65) holds the RLUSD. Donor layers deposit
              and hold shares. A layer withdraws only inside the Batch that creates
              escrows, so no aid money sits loose in a layer account.
direct mode : fallback without the vault. Funds stay on the layer's trust line.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Optional

from xrpl.models.currencies import IssuedCurrency
from xrpl.models.requests import AccountLines, LedgerEntry
from xrpl.models.transactions import VaultCreate, VaultDeposit, VaultWithdraw
from xrpl.wallet import Wallet

from app import xrpl_client as xc


@dataclass(frozen=True)
class Position:
    layer: str
    loose: Decimal  # RLUSD on the layer's own trust line (should be 0 in vault mode)
    shares: int  # raw vault share units held by the layer
    in_vault: Decimal  # RLUSD value of those shares
    vault_total: Decimal  # RLUSD held by the whole vault


def create_vault(programme: Wallet, issuer: str) -> str:
    """Create the RLUSD vault. Returns the vault id."""
    result = xc.submit(
        VaultCreate(
            account=programme.address,
            asset=IssuedCurrency(currency=xc.currency_hex("RLUSD"), issuer=issuer),
        ),
        programme,
    )
    node = xc.created_node(result["meta"], "Vault")
    if node is None:
        raise RuntimeError("VaultCreate succeeded but no Vault object was created")
    return node["LedgerIndex"]


def vault_object(vault_id: str) -> Dict[str, Any]:
    response = xc.client().request(LedgerEntry(vault=vault_id, ledger_index="validated"))
    if not response.is_successful():
        raise RuntimeError(f"vault {vault_id} not found: {response.result.get('error')}")
    return response.result["node"]


def deposit(layer: Wallet, vault_id: str, issuer: str, amount: Decimal | str) -> str:
    result = xc.submit(
        VaultDeposit(account=layer.address, vault_id=vault_id, amount=xc.rlusd(issuer, amount)),
        layer,
    )
    return result["hash"]


def withdraw_tx(layer_address: str, vault_id: str, issuer: str, amount: Decimal | str) -> VaultWithdraw:
    """Unsigned VaultWithdraw, meant to be the first inner transaction of a Batch."""
    return VaultWithdraw(account=layer_address, vault_id=vault_id, amount=xc.rlusd(issuer, amount))


def loose_balance(address: str, issuer: str) -> Decimal:
    lines = xc.client().request(
        AccountLines(account=address, peer=issuer, ledger_index="validated")
    ).result.get("lines", [])
    code = xc.currency_hex("RLUSD")
    for line in lines:
        if line["currency"] == code:
            return Decimal(line["balance"])
    return Decimal(0)


def position(layer_address: str, issuer: str, vault_id: Optional[str]) -> Position:
    loose = loose_balance(layer_address, issuer)
    if not vault_id:
        return Position(layer_address, loose, 0, Decimal(0), Decimal(0))
    vault = vault_object(vault_id)
    total = Decimal(str(vault.get("AssetsTotal", "0")))
    share_id = vault["ShareMPTID"]
    issuance = xc.client().request(
        LedgerEntry(mpt_issuance=share_id, ledger_index="validated")
    ).result["node"]
    outstanding = int(issuance.get("OutstandingAmount", "0"))
    token = xc.client().request(
        LedgerEntry(
            mptoken={"mpt_issuance_id": share_id, "account": layer_address},
            ledger_index="validated",
        )
    )
    shares = int(token.result["node"].get("MPTAmount", "0")) if token.is_successful() else 0
    in_vault = (total * shares / outstanding) if outstanding else Decimal(0)
    return Position(layer_address, loose, shares, in_vault, total)

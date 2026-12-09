"""Offline claim packet: what a survivor's phone signs with no network at all.

The phone holds the household's wallet key. While it still had signal (before the
disaster, at enrolment) it reserved a Ticket on the ledger. A Ticket is a sequence
number set aside for later, so a transaction signed against it stays valid however
many ledgers pass, and the phone does not need to know the current ledger state.

Offline, the phone signs two things:
  1. a CredentialAccept transaction that uses the Ticket and has no expiry;
  2. the envelope below, which binds that transaction to the household and a nonce.

The packet can then travel over anything (Bluetooth mesh, a QR code, a USB key in a
volunteer's pocket). Relays are untrusted: they cannot read a secret (there is none
in it), cannot alter it (signature), cannot replay it (Ticket and nonce are
single-use), and cannot redirect money (the escrows already name the destination).
"""
from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, Dict

from xrpl.core import keypairs
from xrpl.core.binarycodec import decode
from xrpl.models.transactions import CredentialAccept
from xrpl.transaction import sign
from xrpl.wallet import Wallet

VERSION = 1
FEE_DROPS = "200"  # fixed at signing time; generous, since the phone cannot ask the network
MAX_FEE_DROPS = 2000
MAX_PACKET_BYTES = 2048
ALLOWED_TX_FIELDS = {"TransactionType", "Account", "Issuer", "CredentialType", "Sequence",
                     "TicketSequence", "Fee", "SigningPubKey", "TxnSignature", "Flags", "NetworkID"}


class InvalidClaim(Exception):
    """The packet is malformed, forged, or asks for something other than a credential acceptance."""


def _hex(text: str) -> str:
    return text.encode().hex().upper()


def _body(fields: Dict[str, Any]) -> bytes:
    return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()


def build(wallet: Wallet, household_hash: str, issuer: str, credential_type: str,
          ticket_sequence: int, network_id: int | None = None) -> bytes:
    """Runs on the phone, offline. Returns the packet bytes."""
    tx = CredentialAccept(
        account=wallet.address,
        issuer=issuer,
        credential_type=_hex(credential_type),
        sequence=0,
        ticket_sequence=ticket_sequence,
        fee=FEE_DROPS,
        signing_pub_key=wallet.public_key,
        network_id=network_id,
    )
    fields = {
        "v": VERSION,
        "h": household_hash,
        "n": secrets.token_hex(12),
        "t": int(time.time()),
        "pk": wallet.public_key,
        "tx": sign(tx, wallet).blob(),
    }
    fields["sig"] = keypairs.sign(_body(fields), wallet.private_key)
    return _body(fields)


@dataclass(frozen=True)
class Claim:
    household_hash: str
    nonce: str
    signed_at: int
    address: str
    tx_blob: str
    ticket_sequence: int


def verify(packet: bytes, expected_address: str, issuer: str, credential_type: str) -> Claim:
    """Runs on the gateway. Accepts exactly one thing: this household's wallet accepting
    our credential. Anything else, however well signed, is refused and never submitted."""
    if len(packet) > MAX_PACKET_BYTES:
        raise InvalidClaim("packet too large")
    try:
        fields = json.loads(packet.decode())
        signature = bytes.fromhex(fields.pop("sig"))
        public_key = fields["pk"]
        tx = decode(fields["tx"])
    except Exception as exc:
        raise InvalidClaim("packet is not a well-formed claim") from exc
    if fields.get("v") != VERSION:
        raise InvalidClaim("unknown packet version")
    try:
        key_ok = keypairs.derive_classic_address(public_key) == expected_address
        sig_ok = key_ok and keypairs.is_valid_message(_body(fields), signature, public_key)
    except Exception:
        key_ok = sig_ok = False
    if not key_ok:
        raise InvalidClaim("signed by a key that is not the household's registered wallet")
    if not sig_ok:
        raise InvalidClaim("signature does not match the packet")

    unexpected = set(tx) - ALLOWED_TX_FIELDS
    if unexpected:
        raise InvalidClaim(f"transaction carries unexpected fields: {sorted(unexpected)}")
    if tx.get("TransactionType") != "CredentialAccept":
        raise InvalidClaim(f"transaction is a {tx.get('TransactionType')}, only CredentialAccept is relayed")
    if tx.get("Account") != expected_address or tx.get("SigningPubKey") != public_key:
        raise InvalidClaim("transaction is not from the household's wallet")
    if tx.get("Issuer") != issuer or tx.get("CredentialType") != _hex(credential_type):
        raise InvalidClaim("transaction accepts a different credential")
    if tx.get("Sequence") != 0 or not isinstance(tx.get("TicketSequence"), int):
        raise InvalidClaim("transaction does not use a Ticket")
    if int(tx.get("Fee", "0")) > MAX_FEE_DROPS:
        raise InvalidClaim("transaction fee is unreasonably high")
    try:
        signed_at = int(fields["t"])
    except (TypeError, ValueError) as exc:
        raise InvalidClaim("packet has no valid timestamp") from exc
    return Claim(str(fields["h"]), str(fields["n"]), signed_at, expected_address,
                 fields["tx"], tx["TicketSequence"])

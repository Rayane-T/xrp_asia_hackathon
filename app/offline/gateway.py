"""Gateway at the evacuation centre: the first device on the path that has internet.

It receives a claim packet from the mesh, checks it, and turns it into the normal
on-ledger claim: the survivor's pre-signed acceptance submitted, escrows finished.
It holds no key of the survivor and gains nothing by cheating: the only transaction
it can submit for them is the one they signed.

The gateway never decides who is a verified person. The ID check happens at enrolment,
while the phone is online: the identity bridge then puts a credential on the ledger
that waits for the survivor's acceptance. Offline, the phone can only sign that
acceptance. No enrolment, no claim.
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, Optional

from xrpl.models.requests import AccountObjects
from xrpl.models.transactions import CredentialDelete, TicketCreate

from app import db, xrpl_client as xc
from app.identity import credentials as cred, verify
from app.config import get_settings
from app.offline import packet, receipt, sealed
from app.secrets_store import KeyStore

MAX_AGE_SECONDS = 7 * 86400  # a packet may wander in the mesh for days, not for ever
MAX_PACKET_BYTES = 2048
ENROLMENT_TTL = 30 * 86400  # how long an enrolment's ID check stays good


def enrol(household_id: int, national_id: str, face_ok: bool) -> int:
    """Enrolment, online and in person or in the app: ID check, then the credential offer
    and one Ticket are put on the ledger. Returns the Ticket the phone will sign with."""
    ks = KeyStore()
    household = db.one("SELECT * FROM households WHERE id = %s", (household_id,))
    if household is None:
        raise LookupError("unknown household")
    if not verify.id_check(household, national_id, face_ok):
        db.execute(
            "INSERT INTO fraud_events (household_id, stage, rule, score, outcome, detail) "
            "VALUES (%s, 'precheck', 'id_check_failed', 0, 'flag', 'offline enrolment')", (household_id,))
        raise PermissionError("ID check failed")
    cred.issue(ks.wallet("IdentityBridge"), household["wallet_address"], cred.RELIEF_VERIFIED,
               uri=f"relief:household:{household_id}:offline", ttl=ENROLMENT_TTL)
    return ensure_ticket(household_id)


def ensure_ticket(household_id: int) -> int:
    """Enrolment step, done while the phone is online: reserve one Ticket for a future offline claim."""
    ks = KeyStore()
    wallet = ks.wallet(f"Household-{household_id}")
    existing = xc.client().request(
        AccountObjects(account=wallet.address, type="ticket", ledger_index="validated")
    ).result.get("account_objects", [])
    if existing:
        return min(t["TicketSequence"] for t in existing)
    result = xc.submit(TicketCreate(account=wallet.address, ticket_count=1), wallet)
    node = xc.created_node(result["meta"], "Ticket")
    return node["NewFields"]["TicketSequence"]


def device_sign_claim(household_id: int, ticket_sequence: int) -> bytes:
    """What the phone does offline. In this demo the backend plays the phone, because it
    holds the household keys; nothing in here touches the network."""
    ks = KeyStore()
    household = db.one("SELECT household_hash FROM households WHERE id = %s", (household_id,))
    return packet.build(ks.wallet(f"Household-{household_id}"), household["household_hash"],
                        ks.address("IdentityBridge"), cred.RELIEF_VERIFIED, ticket_sequence)


def receive(raw: bytes) -> Dict[str, Any]:
    """Process one packet from the mesh. Raises packet.InvalidClaim or PermissionError on refusal."""
    ks = KeyStore()
    bridge = ks.wallet("IdentityBridge")
    if len(raw) > MAX_PACKET_BYTES:
        raise packet.InvalidClaim("packet is too large")
    try:
        household_hash = str(json.loads(raw.decode()).get("h", ""))
    except Exception as exc:
        raise packet.InvalidClaim("packet is not a well-formed claim") from exc
    household = db.one("SELECT * FROM households WHERE household_hash = %s", (household_hash,))
    if household is None or not household["wallet_address"]:
        raise packet.InvalidClaim("unknown household")
    claim = packet.verify(raw, household["wallet_address"], bridge.address, cred.RELIEF_VERIFIED)
    if household["status"] != "active":
        raise PermissionError("household is held or rejected by the fraud check")
    if claim.signed_at > time.time() + 300 or time.time() - claim.signed_at > MAX_AGE_SECONDS:
        raise packet.InvalidClaim("packet is too old or dated in the future")

    # Replay protection, first line: a household's nonce is accepted once. (Second line:
    # the Ticket is consumed by the ledger, so the same transaction can never apply twice.)
    # The nonce is recorded only after success, so a ledger hiccup does not burn the packet,
    # and it is scoped to the household, so nobody else can spend it in advance.
    if db.one("SELECT 1 AS x FROM offline_claims WHERE household_id = %s AND nonce = %s",
              (household["id"], claim.nonce)):
        raise PermissionError("this packet was already processed (replay)")

    offer = cred.lookup(claim.address, bridge.address, cred.RELIEF_VERIFIED)
    if offer is None:
        raise PermissionError("no enrolment on the ledger: the ID check was never done for this wallet")
    if offer.get("Expiration") is not None and offer["Expiration"] <= xc.ledger_time():
        raise PermissionError("the enrolment has expired: a new ID check is needed")
    accept_hash: Optional[str] = None
    if not offer.get("Flags", 0) & cred.LSF_ACCEPTED:
        try:
            accept_hash = xc.submit_blob(claim.tx_blob)  # the survivor's own signature, unchanged
        except xc.TxFailed as exc:
            raise PermissionError(f"the ledger refused the signed acceptance ({exc.code})") from exc
    released = verify.claim(household["id"])
    db.execute(
        "INSERT INTO offline_claims (household_id, nonce, ticket_sequence, accept_hash, released) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (household_id, nonce) DO NOTHING",
        (household["id"], claim.nonce, claim.ticket_sequence, accept_hash, len(released)))
    return {"household_id": household["id"], "accept_hash": accept_hash, "released": released,
            "nonce": claim.nonce}


# ------------------------------------------------------------------ sealed transport and receipts
def _private_key():
    return sealed.gateway_private_key(get_settings().secrets_key.encode())


def public_key() -> bytes:
    """What a phone stores at enrolment, to seal its claims for this gateway."""
    return sealed.public_bytes(_private_key())


def receive_sealed(sealed_claim: bytes) -> bytes:
    """What the gateway does with bytes from the mesh: open, process, answer.

    Returns a sealed, signed receipt for the phone: what was released, or why the claim
    was refused. A packet that cannot be opened or is not authentic gets no answer at all
    (raises): the gateway does not spend radio time, or signatures, on strangers.
    """
    try:
        raw, receipt_key = sealed.open_claim(sealed_claim, _private_key())
    except sealed.SealError as exc:
        raise packet.InvalidClaim(str(exc)) from exc
    bridge = KeyStore().wallet("IdentityBridge")
    try:
        out = receive(raw)
        answer = receipt.build(bridge, out["nonce"], out["released"], out["accept_hash"])
    except PermissionError as exc:  # raised only after the packet's signature was verified
        answer = receipt.build(bridge, str(json.loads(raw.decode())["n"]), refusal=str(exc))
    return sealed.seal_receipt(answer, receipt_key)


def revoke(household_id: int, reason: str = "phone reported lost or stolen") -> Optional[str]:
    """Lost or stolen phone: the bridge deletes the credential from the ledger.

    From the next validated ledger on, nothing can be released to that wallet: the keeper's
    gate reads the credential, and an offline packet from the old phone is refused. The
    household enrols again, with a new ID check, to get a new one. Returns the hash, or None
    if there was nothing to revoke.
    """
    ks = KeyStore()
    bridge = ks.wallet("IdentityBridge")
    household = db.one("SELECT * FROM households WHERE id = %s", (household_id,))
    if household is None:
        raise LookupError("unknown household")
    if cred.lookup(household["wallet_address"], bridge.address, cred.RELIEF_VERIFIED) is None:
        return None
    result = xc.submit(CredentialDelete(account=bridge.address, subject=household["wallet_address"],
                                        credential_type=cred._hex(cred.RELIEF_VERIFIED)), bridge)
    db.execute("INSERT INTO notifications (audience, kind, body, tx_hash) VALUES ('coordinator', %s, %s, %s)",
               ("credential_revoked", f"household {household_id}: {reason[:120]}", result["hash"]))
    return result["hash"]

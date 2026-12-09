"""Offline claim end to end on a ledger. Skipped without a node, Postgres and bootstrap."""
import time

import pytest

from app import db, registry, xrpl_client as xc
from app.disburse import engine, escrow as esc
from app.identity import credentials as cred
from app.offline import gateway, mesh, packet, receipt, sealed
from app.secrets_store import KeyStore


def _ready() -> bool:
    try:
        xc.ledger_time()
        db.one("SELECT 1 AS ok")
        return KeyStore().has("IdentityBridge")
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _ready(), reason="needs a node, Postgres and bootstrap")


def _national_id(household_hash):
    return next(r["national_id"] for r in registry.synthetic_households()
                if registry.salted_hash("household", r["key"]) == household_hash)


def _unverified_household():
    ks = KeyStore()
    bridge = ks.address("IdentityBridge")
    for h in db.query("SELECT * FROM households WHERE status = 'active' AND wallet_address IS NOT NULL "
                      "ORDER BY id DESC"):
        if cred.lookup(h["wallet_address"], bridge, cred.RELIEF_VERIFIED) is None:
            return h
    pytest.skip("every household is already verified on this ledger")


def test_offline_claim_through_the_mesh_releases_the_escrows_and_cannot_be_replayed():
    ks = KeyStore()
    h = _unverified_household()
    # Without enrolment (no ID check on the ledger) a correctly signed packet is refused.
    early = gateway.device_sign_claim(h["id"], gateway.ensure_ticket(h["id"]))
    with pytest.raises(PermissionError, match="no enrolment"):
        gateway.receive(early)
    with pytest.raises(PermissionError, match="ID check failed"):
        gateway.enrol(h["id"], "SYN-WRONG", face_ok=True)
    ticket = gateway.enrol(h["id"], _national_id(h["household_hash"]), face_ok=True)  # online, ID checked
    disaster = f"OFF-{int(time.time())}"
    engine.run(disaster, "earthquake", {h["zone_code"]: 85}, attestation_hash="0F" * 32, simulated=True)
    # Any open grant counts: an earlier run may already hold this household's cap.
    rows = db.query("SELECT * FROM allocations WHERE household_id = %s AND state = 'open' AND cancel_after > %s",
                    (h["id"], xc.ledger_time() + 30))
    assert rows

    raw = gateway.device_sign_claim(h["id"], ticket)  # offline from here ...
    radio = mesh.demo_mesh(seed=11, loss=0.3)
    arrived = radio.send("survivor-phone", raw, message_id=1)
    assert arrived == raw  # ... until the gateway

    out = gateway.receive(arrived)
    assert out["accept_hash"] and len(out["released"]) >= len(rows)
    assert cred.is_valid(h["wallet_address"], ks.address("IdentityBridge"), cred.RELIEF_VERIFIED)
    assert all(esc.lookup(r["owner_address"], r["escrow_sequence"]) is None for r in rows)

    with pytest.raises(PermissionError, match="replay"):
        gateway.receive(arrived)
    # Even without our database, the ledger refuses the same signed transaction twice.
    with pytest.raises(Exception):
        xc.submit_blob(packet.verify(raw, h["wallet_address"], ks.address("IdentityBridge"),
                                     cred.RELIEF_VERIFIED).tx_blob, timeout=10)


def test_gateway_refuses_a_packet_signed_by_someone_else_for_this_household():
    from xrpl.wallet import Wallet
    ks = KeyStore()
    h = _unverified_household()
    forged = packet.build(Wallet.create(), h["household_hash"], ks.address("IdentityBridge"),
                          cred.RELIEF_VERIFIED, 1)
    with pytest.raises(packet.InvalidClaim):
        gateway.receive(forged)
    assert cred.lookup(h["wallet_address"], ks.address("IdentityBridge"), cred.RELIEF_VERIFIED) is None


def test_sealed_claim_over_relay_boxes_returns_a_signed_receipt_and_a_revoked_phone_is_refused():
    ks = KeyStore()
    bridge = ks.address("IdentityBridge")
    h = _unverified_household()
    ticket = gateway.enrol(h["id"], _national_id(h["household_hash"]), face_ok=True)
    engine.run(f"BOX-{int(time.time())}", "flood", {h["zone_code"]: 85}, attestation_hash="0B" * 32, simulated=True)

    def claim_through_the_mesh(seed):
        raw = gateway.device_sign_claim(h["id"], ticket)                 # on the phone, offline
        nonce = packet.verify(raw, h["wallet_address"], bridge, cred.RELIEF_VERIFIED).nonce
        box, receipt_key = sealed.seal(raw, gateway.public_key())
        radio = mesh.demo_mesh(seed=seed, loss=0.3)
        arrived = radio.send(mesh.SURVIVOR, box, message_id=seed)
        assert arrived == box and any(x.radio == "LoRa" for x in radio.hops)
        answer = gateway.receive_sealed(arrived)                         # at the gateway
        back = radio.send(mesh.GATEWAY, answer, message_id=seed + 1, destination=mesh.SURVIVOR)
        return receipt.verify(sealed.open_receipt(back, receipt_key), bridge, nonce)   # on the phone again

    seen = claim_through_the_mesh(21)
    assert seen["ok"] and seen["released"] and seen["accept"]
    paid = db.query("SELECT amount FROM allocations WHERE household_id = %s AND state = 'released' "
                    "AND finish_hash LIKE ANY(%s)", (h["id"], [tx + "%%" for _, _, tx in seen["released"]]))
    assert sum(r["amount"] for r in paid) == seen["total"]               # the receipt tells the truth

    # The phone is reported lost: the credential leaves the ledger, and the next claim is refused
    # with a signed explanation instead of silence.
    assert gateway.revoke(h["id"])
    assert cred.lookup(h["wallet_address"], bridge, cred.RELIEF_VERIFIED) is None
    assert gateway.revoke(h["id"]) is None
    again = claim_through_the_mesh(31)
    assert not again["ok"] and "no enrolment" in again["why"] and again["released"] == []

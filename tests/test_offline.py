"""Offline claim packet and mesh framing, without a ledger."""
import json

import pytest
from xrpl.core import keypairs
from xrpl.models.transactions import Payment
from xrpl.transaction import sign
from xrpl.wallet import Wallet

from decimal import Decimal

from app.offline import mesh, packet, receipt, sealed

ISSUER = Wallet.create().address
TYPE = "RELIEF_VERIFIED"


def make(wallet=None, ticket=7):
    wallet = wallet or Wallet.create()
    return wallet, packet.build(wallet, "hh-hash", ISSUER, TYPE, ticket)


def resign(wallet, fields):
    fields = {k: v for k, v in fields.items() if k != "sig"}
    fields["sig"] = keypairs.sign(packet._body(fields), wallet.private_key)
    return packet._body(fields)


def test_valid_packet_is_accepted_and_uses_the_ticket():
    wallet, raw = make()
    claim = packet.verify(raw, wallet.address, ISSUER, TYPE)
    assert claim.ticket_sequence == 7 and claim.household_hash == "hh-hash" and claim.address == wallet.address


def test_packet_signed_by_another_key_is_refused():
    wallet, raw = make()
    with pytest.raises(packet.InvalidClaim, match="not the household's registered wallet"):
        packet.verify(raw, Wallet.create().address, ISSUER, TYPE)


def test_relay_cannot_alter_the_packet():
    wallet, raw = make()
    fields = json.loads(raw)
    fields["h"] = "another-household"
    with pytest.raises(packet.InvalidClaim, match="signature does not match"):
        packet.verify(packet._body(fields), wallet.address, ISSUER, TYPE)


def test_gateway_never_relays_a_payment_even_if_validly_signed():
    wallet = Wallet.create()
    fields = json.loads(make(wallet)[1])
    steal = Payment(account=wallet.address, destination=Wallet.create().address, amount="1000000",
                    sequence=0, ticket_sequence=7, fee="200", signing_pub_key=wallet.public_key)
    fields["tx"] = sign(steal, wallet).blob()
    with pytest.raises(packet.InvalidClaim):
        packet.verify(resign(wallet, fields), wallet.address, ISSUER, TYPE)


def test_credential_from_another_issuer_or_type_is_refused():
    wallet = Wallet.create()
    other = packet.build(wallet, "hh-hash", Wallet.create().address, TYPE, 7)
    with pytest.raises(packet.InvalidClaim, match="different credential"):
        packet.verify(other, wallet.address, ISSUER, TYPE)
    other = packet.build(wallet, "hh-hash", ISSUER, "SOMETHING_ELSE", 7)
    with pytest.raises(packet.InvalidClaim, match="different credential"):
        packet.verify(other, wallet.address, ISSUER, TYPE)


def test_garbage_and_oversized_packets_are_refused():
    wallet = Wallet.create()
    for raw in (b"", b"not json", b"{}", b"x" * 5000):
        with pytest.raises(packet.InvalidClaim):
            packet.verify(raw, wallet.address, ISSUER, TYPE)


def test_fragment_and_reassemble_in_any_order_with_duplicates():
    _, raw = make()
    frames = mesh.fragment(raw, 42)
    assert len(frames) > 1 and all(len(f) <= mesh.BLE_PAYLOAD for f in frames)
    r = mesh.Reassembler()
    out = None
    for f in list(reversed(frames)) + frames:
        out = out or r.add(f)
    assert out == raw


def test_corrupted_frame_is_detected():
    _, raw = make()
    frames = mesh.fragment(raw, 42)
    bad = frames[0][:-1] + bytes([frames[0][-1] ^ 0xFF])
    r = mesh.Reassembler()
    assert all(r.add(f) is None for f in [bad] + frames[1:])


def test_mesh_delivers_over_a_lossy_radio_and_records_hops():
    _, raw = make()
    m = mesh.demo_mesh(seed=3, loss=0.35)
    assert m.send("survivor-phone", raw, 1) == raw
    assert any(not h.delivered for h in m.hops) and any(h.receiver == m.gateway for h in m.hops)


def test_mesh_gives_up_when_the_gateway_is_unreachable():
    _, raw = make()
    m = mesh.demo_mesh(seed=1, loss=1.0)
    assert m.send("survivor-phone", raw, 1) is None


def test_no_phone_relays_the_same_frame_twice_in_a_round():
    _, raw = make()
    m = mesh.demo_mesh(seed=5, loss=0.0)
    m.send("survivor-phone", raw, 1)
    delivered = [(h.round, h.receiver, h.frame) for h in m.hops if h.delivered]
    assert len(delivered) == len(set(delivered))


# ---------------------------------------------------------------- relay boxes, sealing, receipts
def test_phones_alone_cannot_cross_the_gap_but_relay_boxes_can():
    _, raw = make()
    alone = mesh.demo_mesh(seed=2, loss=0.0, relay_boxes=False)
    assert alone.send(mesh.SURVIVOR, raw, 1) is None
    boxed = mesh.demo_mesh(seed=2, loss=0.3)
    assert boxed.send(mesh.SURVIVOR, raw, 1) == raw
    radios = {(h.sender, h.receiver): h.radio for h in boxed.hops}
    assert radios[("relay-box-school", "relay-box-town-hall")] == "LoRa"
    assert radios[("relay-box-town-hall", mesh.GATEWAY)] == "LoRa"
    assert all(radio == "BLE" for (a, b), radio in radios.items() if "phone" in a or "phone" in b)
    counts = mesh.summary(boxed)
    assert counts["lora"] > 0 and counts["ble"] > 0 and counts["lora_airtime_ms"] == counts["lora"] * 300


def test_a_message_can_travel_back_from_the_gateway_to_the_phone():
    m = mesh.demo_mesh(seed=4, loss=0.3)
    assert m.send(mesh.GATEWAY, b"receipt" * 40, 9, destination=mesh.SURVIVOR) == b"receipt" * 40


def _gateway_key():
    return sealed.gateway_private_key(b"a long-term gateway secret")


def test_sealed_claim_hides_the_household_and_opens_only_at_the_gateway():
    wallet, raw = make()
    key = _gateway_key()
    box, receipt_key = sealed.seal(raw, sealed.public_bytes(key))
    assert b"hh-hash" not in box and wallet.address.encode() not in box  # a relay sees neither
    assert len(box) == len(raw) + sealed.OVERHEAD
    opened, gateway_receipt_key = sealed.open_claim(box, key)
    assert opened == raw and gateway_receipt_key == receipt_key
    with pytest.raises(sealed.SealError):  # another gateway cannot open it
        sealed.open_claim(box, sealed.gateway_private_key(b"someone else"))
    tampered = box[:-1] + bytes([box[-1] ^ 1])
    with pytest.raises(sealed.SealError):
        sealed.open_claim(tampered, key)
    for junk in (b"", b"\x01" + b"\x00" * 10, b"\x02" + box[1:]):
        with pytest.raises(sealed.SealError):
            sealed.open_claim(junk, key)


def test_two_seals_of_the_same_claim_look_unrelated():
    _, raw = make()
    public = sealed.public_bytes(_gateway_key())
    assert sealed.seal(raw, public)[0] != sealed.seal(raw, public)[0]


def test_receipt_round_trip_and_only_the_phone_can_read_it():
    bridge = Wallet.create()
    raw = receipt.build(bridge, "nonce-1", [{"layer": "NATIONAL", "amount": "750.00", "hash": "AB" * 32}], "CD" * 32)
    key = b"k" * 32
    box = sealed.seal_receipt(raw, key)
    assert b"NATIONAL" not in box
    seen = receipt.verify(sealed.open_receipt(box, key), bridge.address, "nonce-1")
    assert seen["ok"] and seen["released"] == [("NATIONAL", Decimal("750"), "AB" * 8)] and seen["total"] == 750
    with pytest.raises(sealed.SealError):
        sealed.open_receipt(box, b"x" * 32)


def test_forged_altered_or_recycled_receipts_are_refused_by_the_phone():
    bridge, stranger = Wallet.create(), Wallet.create()
    good = receipt.build(bridge, "nonce-1", [{"layer": "NGO", "amount": 300, "hash": "EE" * 32}])
    with pytest.raises(receipt.InvalidReceipt, match="another claim"):   # an old receipt replayed
        receipt.verify(good, bridge.address, "nonce-2")
    forged = receipt.build(stranger, "nonce-1", [{"layer": "NGO", "amount": 300, "hash": "EE" * 32}])
    with pytest.raises(receipt.InvalidReceipt, match="not signed"):
        receipt.verify(forged, bridge.address, "nonce-1")
    altered = good.replace(b'"300"', b'"900"')
    with pytest.raises(receipt.InvalidReceipt, match="not signed"):
        receipt.verify(altered, bridge.address, "nonce-1")
    for junk in (b"", b"{}", b"x" * 5000):
        with pytest.raises(receipt.InvalidReceipt):
            receipt.verify(junk, bridge.address, "nonce-1")


def test_refusal_receipt_tells_the_phone_why():
    bridge = Wallet.create()
    seen = receipt.verify(receipt.build(bridge, "n", refusal="the enrolment has expired"), bridge.address, "n")
    assert not seen["ok"] and seen["released"] == [] and "expired" in seen["why"]


def test_sealed_claim_and_receipt_fit_the_radio():
    _, raw = make()
    box, _ = sealed.seal(raw, sealed.public_bytes(_gateway_key()))
    assert len(mesh.fragment(box, 1)) <= 6
    answer = receipt.build(Wallet.create(), "n" * 24, [
        {"layer": name, "amount": "1234.56", "hash": "AB" * 32} for name in ("NATIONAL", "PREFECTURE", "NGO")], "CD" * 32)
    assert len(mesh.fragment(sealed.seal_receipt(answer, b"k" * 32), 2)) <= 4

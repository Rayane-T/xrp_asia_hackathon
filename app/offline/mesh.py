"""Two-tier relay mesh: phones over Bluetooth Low Energy, fixed relay boxes over LoRa.

Survivors only ever use their phone. Phones pass a claim to each other over short
Bluetooth hops (tens of metres). That alone cannot cross the gap between two groups of
people, so the town hall or an NGO installs a few cheap fixed relay boxes (an ESP32 with
a Bluetooth and a LoRa radio, on a battery) in shelters, town halls or rescue vehicles.
A box picks a claim up from any phone nearby and carries it over long LoRa hops
(kilometres) along a backbone to a gateway that has internet. Receipts travel the same
way back.

What is real here: the framing (a message is cut into frames that fit one radio payload,
each with a message id, an index and a checksum), the flooding protocol (time-to-live,
duplicate suppression, retransmission), the reassembly, and the two kinds of link.
What is simulated: both radios. Nodes are points on a small map and a frame crosses a
link with some probability. On real hardware `Mesh._deliver` becomes a BLE GATT write or
a LoRa transmission; that part is roadmap, not built, and nothing here has run on a device.
"""
from __future__ import annotations

import random
import struct
import zlib
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Set, Tuple

BLE_PAYLOAD = 180  # usable bytes per frame after a negotiated ATT MTU of about 185
# The same frame also fits one LoRa packet at the faster data rates (up to 222 bytes at
# SF7/125 kHz); slower, longer-range settings would need smaller frames.
LORA_FRAME_AIRTIME_MS = 300  # rough airtime of one such frame at SF7/125 kHz, for the trace only
HEADER = struct.Struct(">IBBI")  # message id, frame index, frame count, CRC-32 of the whole message
MAX_FRAMES = 32


def fragment(message: bytes, message_id: int) -> List[bytes]:
    size = BLE_PAYLOAD - HEADER.size
    chunks = [message[i:i + size] for i in range(0, len(message), size)] or [b""]
    if len(chunks) > MAX_FRAMES:
        raise ValueError("message too large for the mesh")
    crc = zlib.crc32(message)
    return [HEADER.pack(message_id, i, len(chunks), crc) + chunk for i, chunk in enumerate(chunks)]


class Reassembler:
    """Collects frames in any order, with duplicates, and returns the message once complete and intact."""

    MAX_MESSAGES = 64  # messages being reassembled at once; the oldest is dropped beyond that

    def __init__(self) -> None:
        self._parts: Dict[int, Dict[int, bytes]] = {}  # insertion-ordered: oldest first

    def add(self, frame: bytes) -> Optional[bytes]:
        if len(frame) < HEADER.size or len(frame) > BLE_PAYLOAD:
            return None
        message_id, index, count, crc = HEADER.unpack(frame[:HEADER.size])
        if count == 0 or count > MAX_FRAMES or index >= count:
            return None
        if message_id not in self._parts and len(self._parts) >= self.MAX_MESSAGES:
            del self._parts[next(iter(self._parts))]  # bounded memory: a flood cannot grow it
        parts = self._parts.setdefault(message_id, {})
        parts.setdefault(index, frame[HEADER.size:])
        if len(parts) < count or any(i not in parts for i in range(count)):
            return None
        message = b"".join(parts[i] for i in range(count))
        del self._parts[message_id]  # done, or corrupted: either way start clean
        if zlib.crc32(message) != crc:
            return None  # wait for a retransmission
        return message


@dataclass
class Hop:
    round: int
    sender: str
    receiver: str
    frame: int
    delivered: bool
    radio: str = "BLE"  # "BLE" between phones and boxes, "LoRa" on the backbone


@dataclass
class Mesh:
    """Nodes within radio range of each other. One of them, the gateway, has internet.

    `links` lists who can hear whom. A pair listed in `backbone` is a long LoRa hop between
    fixed relay boxes (or a box and the gateway); every other link is a short Bluetooth hop.
    """

    links: Dict[str, List[str]]
    gateway: str
    loss: float = 0.2
    ttl: int = 8
    seed: Optional[int] = None
    backbone: FrozenSet[FrozenSet[str]] = frozenset()
    backbone_loss: float = 0.05  # fixed antennas with line of sight lose far fewer frames
    hops: List[Hop] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)

    def radio(self, sender: str, receiver: str) -> str:
        return "LoRa" if frozenset((sender, receiver)) in self.backbone else "BLE"

    def _deliver(self, sender: str, receiver: str) -> bool:
        loss = self.backbone_loss if self.radio(sender, receiver) == "LoRa" else self.loss
        return self._rng.random() >= loss  # the simulated radio

    def send(self, source: str, message: bytes, message_id: int, max_rounds: int = 8,
             destination: Optional[str] = None) -> Optional[bytes]:
        """Flood `message` from `source`. Returns what the destination (the gateway unless
        told otherwise) reassembled, or None. A receipt goes back with destination=the phone."""
        destination = destination or self.gateway
        frames = fragment(message, message_id)
        inbox = Reassembler()
        for round_no in range(1, max_rounds + 1):  # the source retransmits until it all arrived
            seen: Dict[str, Set[int]] = {}
            queue: List[Tuple[str, int, int]] = [(source, i, self.ttl) for i in range(len(frames))]
            for node, index, _ in queue:
                seen.setdefault(node, set()).add(index)
            while queue:
                sender, index, ttl = queue.pop(0)
                if ttl == 0:
                    continue
                for receiver in self.links.get(sender, []):
                    if index in seen.get(receiver, set()):
                        continue  # duplicate suppression: a node relays each frame once
                    ok = self._deliver(sender, receiver)
                    self.hops.append(Hop(round_no, sender, receiver, index, ok, self.radio(sender, receiver)))
                    if not ok:
                        continue
                    seen.setdefault(receiver, set()).add(index)
                    if receiver == destination:
                        done = inbox.add(frames[index])
                        if done is not None:
                            return done
                    else:
                        queue.append((receiver, index, ttl - 1))
        return None


GATEWAY = "evacuation-centre-gateway"
SURVIVOR = "survivor-phone"


def demo_mesh(seed: Optional[int] = None, loss: float = 0.2, relay_boxes: bool = True) -> Mesh:
    """A survivor in a cut-off district, two phones nearby, and an evacuation centre two
    kilometres away. Phones alone cannot bridge that gap. Two fixed relay boxes (one at the
    district's school, one on the town hall roof) form the backbone to the gateway.

    With relay_boxes=False the same map has no backbone: the claim goes nowhere.
    """
    links = {
        SURVIVOR: ["neighbour-phone", "passer-by-phone"],
        "neighbour-phone": [SURVIVOR, "passer-by-phone"],
        "passer-by-phone": [SURVIVOR, "neighbour-phone"],
        GATEWAY: [],
    }
    backbone: Set[FrozenSet[str]] = set()
    if relay_boxes:
        links["neighbour-phone"].append("relay-box-school")
        links["passer-by-phone"].append("relay-box-school")
        links["relay-box-school"] = ["neighbour-phone", "passer-by-phone", "relay-box-town-hall"]
        links["relay-box-town-hall"] = ["relay-box-school", GATEWAY]
        links[GATEWAY] = ["relay-box-town-hall"]
        backbone = {frozenset(("relay-box-school", "relay-box-town-hall")),
                    frozenset(("relay-box-town-hall", GATEWAY))}
    return Mesh(links, GATEWAY, loss=loss, seed=seed, backbone=frozenset(backbone))


def summary(mesh: Mesh, since: int = 0) -> Dict[str, int]:
    """Counts for a trace: transmissions, losses and LoRa airtime from hop number `since` on."""
    hops = mesh.hops[since:]
    lora = sum(1 for h in hops if h.radio == "LoRa")
    return {"total": len(hops), "lost": sum(1 for h in hops if not h.delivered),
            "ble": len(hops) - lora, "lora": lora, "lora_airtime_ms": lora * LORA_FRAME_AIRTIME_MS,
            "rounds": hops[-1].round if hops else 0}

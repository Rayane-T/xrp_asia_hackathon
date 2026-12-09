"""Checkpoint 0: which amendments the plan needs are enabled on the target network.

Usage:  python scripts/check_amendments.py            # public Devnet
        python scripts/check_amendments.py http://127.0.0.1:5005

An amendment id is the first half of the SHA-512 of its name; the ledger's
Amendments object lists the enabled ones. Read-only: sends no transaction.
"""
import hashlib
import sys

from xrpl.clients import JsonRpcClient
from xrpl.models.requests import LedgerEntry, ServerInfo

DEVNET = "https://s.devnet.rippletest.net:51234"
AMENDMENTS_INDEX = "7DB0788C020F02780A673DC74757F23823FA3014C1866E72CC4CD8B226CD6EF4"

REQUIRED = ["TokenEscrow", "Credentials", "PriceOracle", "SingleAssetVault", "BatchV1_1"]
OPTIONAL = ["fixBatchV1_2", "fixTokenEscrowV1", "DeepFreeze", "PermissionedDomains",
            "PermissionDelegationV1_1", "DID", "LendingProtocol", "LendingProtocolV1_2", "fixCleanup3_5_0",
            "SmartEscrow"]
# Amendments old enough to be retired are always on and no longer listed.
RETIRED_OK = ["Clawback", "MultiSign", "Escrow", "CryptoConditions"]


def amendment_id(name: str) -> str:
    return hashlib.sha512(name.encode()).digest()[:32].hex().upper()


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else DEVNET
    client = JsonRpcClient(url)
    info = client.request(ServerInfo()).result["info"]
    print(f"node {url}  (3.5.0 is the current release)  build {info.get('build_version')}  network_id {info.get('network_id')}")
    node = client.request(LedgerEntry(index=AMENDMENTS_INDEX, ledger_index="validated")).result["node"]
    enabled = set(node.get("Amendments", []))
    missing = []
    for name in REQUIRED + OPTIONAL:
        on = amendment_id(name) in enabled
        kind = "required" if name in REQUIRED else "optional"
        print(f"  {name:28s} {'ENABLED' if on else 'no':8s} ({kind})")
        if not on and name in REQUIRED:
            missing.append(name)
    print(f"  (always on, retired: {', '.join(RETIRED_OK)})")
    if missing:
        fallback = []
        if "SingleAssetVault" in missing:
            fallback.append("POOL_MODE=direct")
        if "BatchV1_1" in missing:
            fallback.append("BATCH_MODE=off")
        print("MISSING:", ", ".join(missing), "->", " ".join(fallback) or "cannot run on this network")
        return 1
    if amendment_id("LendingProtocolV1_2") not in enabled:
        print("NOTE: without LendingProtocolV1_2 a Batch cannot contain Vault transactions;")
        print("      BATCH_MODE=auto will withdraw first, then batch the escrows.")
    print("OK: every required amendment is enabled")
    return 0


if __name__ == "__main__":
    sys.exit(main())

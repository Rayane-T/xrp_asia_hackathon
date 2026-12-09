"""Checkpoints 3 and 4 end to end, from the command line (no dashboard needed).

  1. three agents score a simulated earthquake; two co-sign the on-chain attestation,
     which triggers one escrow per household per donor layer
  2. one household claims; its escrows are finished
  3. everything else expires; the keeper cancels and re-deposits into the vault

Usage:  python scripts/demo_flow.py [--claim HOUSEHOLD_ID]
Needs:  scripts/bootstrap.py run first, Postgres up.
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, registry, xrpl_client as xc  # noqa: E402
from app.identity import verify  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.disburse import engine, keeper, pool  # noqa: E402
from app.oracle import attest, simulate  # noqa: E402
from app.rules import engine as rules_engine  # noqa: E402
from app.secrets_store import KeyStore  # noqa: E402

LAYERS = ["DonorNational", "DonorPrefecture", "DonorNGO"]


def positions(ks: KeyStore) -> None:
    issuer, vault = ks.meta("issuer"), ks.meta("vault_id") or None
    for name in LAYERS:
        p = pool.position(ks.address(name), issuer, vault)
        print(f"    {name:16s} in pool {p.in_vault if vault else p.loose:>10}  loose {p.loose}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--claim", type=int, default=None)
    args = parser.parse_args()
    db.require()
    ks = KeyStore()
    ks.require("Issuer", "OracleCommittee", "IdentityBridge", *LAYERS)
    disaster = f"EQ-SIM-{int(time.time())}"
    settings = get_settings()
    rules = rules_engine.load_rules(settings.rules_path)
    shindo = {"JP-17-201": "6+", "JP-17-202": "6-", "JP-17-204": "5-"}

    print("donor positions before"); positions(ks)
    print(f"simulated earthquake {disaster}, shindo per zone {shindo}")
    started = time.time()
    readings = simulate.event("earthquake", shindo, rules)
    att = attest.attest(disaster, "earthquake", readings, rules["hazards"]["earthquake"]["weights"],
                        rules_engine.rules_hash(settings.rules_path), simulated=True)
    if not att["attested"]:
        print("  no attestation:", att["reason"]); return 1
    print(f"  attested by {att['signers']} (2 of 3 needed), scores {att['scores']}")
    print(f"  {xc.explorer_tx(att['hash'])}")
    summary = engine.run_from_attestation(att["hash"])
    print(f"  {summary['created']} escrows created for {summary['households']} households "
          f"in {time.time() - started:.1f} s ({summary['failed']} failed)  {summary['layers']}")
    print("donor positions with aid locked in escrow"); positions(ks)

    rows = db.query("SELECT household_id, count(*) AS n, sum(amount) AS total FROM allocations "
                    "WHERE disaster_id = %s AND state = 'open' GROUP BY household_id ORDER BY n DESC, 1",
                    (disaster,))
    if not rows:
        print("no escrow was created"); return 1
    # A household verified in an earlier run would be paid at once, with nothing to show:
    # prefer one that has not passed the ID check yet.
    fresh = [r["household_id"] for r in rows if not verify.credential_on_ledger(
        db.one("SELECT * FROM households WHERE id = %s", (r["household_id"],)))]
    claimant = args.claim or (fresh[0] if fresh else rows[0]["household_id"])
    print(f"household {claimant}: a claim before the ID check must be refused")
    released = []
    try:
        released = verify.claim(claimant)
        if not verify.credential_on_ledger(db.one("SELECT * FROM households WHERE id = %s", (claimant,))):
            print("    ERROR: released without a credential"); return 1
        print("    (already verified in an earlier run: its credential is on the ledger, so it is paid at once)")
    except PermissionError as exc:
        print(f"    refused: {exc}")
    national_id = next(r["national_id"] for r in registry.synthetic_households()
                       if registry.salted_hash("household", r["key"]) ==
                       db.one("SELECT household_hash FROM households WHERE id = %s", (claimant,))["household_hash"])
    proof = verify.verify_and_issue(claimant, national_id, face_ok=True)
    print(f"    ID check passed; RELIEF_VERIFIED credential on the ledger {proof}")
    released = released + verify.claim(claimant)
    for item in released:
        print(f"    released {item['amount']} RLUSD from {item['layer']}  {xc.explorer_tx(item['hash'])}")
    if not released:
        print("    ERROR: nothing was released to the verified household (escrows already expired?)")
        return 1

    last = db.one("SELECT max(cancel_after) AS t FROM allocations WHERE disaster_id = %s AND state = 'open'",
                  (disaster,))["t"]
    wait = max(0, int(last or 0) - xc.ledger_time())
    print(f"waiting for the remaining escrows to expire (up to {wait // 60 + 1} min); the keeper returns them to the pool")
    while db.one("SELECT count(*) AS n FROM allocations WHERE disaster_id = %s AND state = 'open'",
                 (disaster,))["n"]:
        for item in keeper.sweep():
            print(f"    expired: {item['amount']} RLUSD back to {item['layer']}")
        time.sleep(3)
    print("donor positions after"); positions(ks)
    states = db.query("SELECT state, count(*) AS n, sum(amount) AS total FROM allocations "
                      "WHERE disaster_id = %s GROUP BY state", (disaster,))
    print("  ", {r["state"]: (r["n"], str(r["total"])) for r in states})
    return 0


if __name__ == "__main__":
    sys.exit(main())

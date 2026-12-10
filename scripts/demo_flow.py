"""The whole flow from the command line, on the ledger (no dashboard needed).

  1. a simulated typhoon makes landfall on Osaka Bay: three agents score it, two co-sign the
     on-chain attestation, which triggers one escrow per household per donor layer
  2. one household claims: refused before the ID check, paid after it
  3. a flood follows while the typhoon's aid is still running, on two of the same wards: the
     households already reached are not paid twice, they receive the difference or nothing
  4. everything unclaimed expires; the keeper cancels each escrow on the ledger (EscrowCancel)
     and re-deposits the refund into the vault

Usage:  python scripts/demo_flow.py [--claim HOUSEHOLD_ID] [--no-flood]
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
    parser.add_argument("--no-flood", action="store_true", help="skip the second, overlapping disaster")
    args = parser.parse_args()
    db.require()
    ks = KeyStore()
    ks.require("Issuer", "OracleCommittee", "IdentityBridge", *LAYERS)
    disaster = f"TY-SIM-{int(time.time())}"
    settings = get_settings()
    rules = rules_engine.load_rules(settings.rules_path)
    rules_hash = rules_engine.rules_hash(settings.rules_path)
    wind = {"JP-27-104": "47", "JP-27-107": "38", "JP-27-125": "29"}   # m/s, strongest on the north shore

    print("donor positions before"); positions(ks)
    print(f"simulated typhoon {disaster}, maximum sustained wind per ward (m/s) {wind}")
    started = time.time()
    readings = simulate.event("typhoon", wind, rules, seed=disaster)
    att = attest.attest(disaster, "typhoon", readings, rules["hazards"]["typhoon"]["weights"],
                        rules_hash, simulated=True)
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

    both = [disaster]
    if not args.no_flood:
        flood = f"FL-SIM-{int(time.time())}"
        rain = {"JP-27-107": "300", "JP-27-125": "450"}   # mm in 24 h: tier 2 again in Minato, tier 3 in Suminoe
        print(f"simulated flood {flood} while the typhoon's aid is still running, rain per ward (mm in 24 h) {rain}")
        readings = simulate.event("flood", rain, rules, seed=flood)
        second = attest.attest(flood, "flood", readings, rules["hazards"]["flood"]["weights"], rules_hash,
                               simulated=True)
        if not second["attested"]:
            print("  no attestation:", second["reason"]); return 1
        print(f"  attested by {second['signers']}, scores {second['scores']}")
        print(f"  {xc.explorer_tx(second['hash'])}")
        summary = engine.run_from_attestation(second["hash"])
        overlap = summary["overlap"]
        print(f"  {overlap['households']} households already held aid from the typhoon: {overlap['difference']} "
              f"receive the difference, {overlap['covered']} are already covered and receive nothing more")
        print(f"  {summary['created']} escrows created ({summary['failed']} failed)  {summary['layers']}")
        held = db.query(
            "SELECT a.household_id, a.layer, sum(a.amount) AS total FROM allocations a "
            "WHERE a.disaster_id = ANY(%s) AND a.state IN ('open', 'released') "
            "GROUP BY a.household_id, a.layer", ([disaster, flood],))
        caps = {layer: cfg["household_cap"] for layer, cfg in rules["donors"].items()}
        if any(r["total"] > caps[r["layer"]] for r in held):
            print("    ERROR: a household holds more than a donor's cap across the two disasters"); return 1
        print("  no household holds more than a donor's cap across the two disasters")
        both.append(flood)

    last = db.one("SELECT max(cancel_after) AS t FROM allocations WHERE disaster_id = ANY(%s) AND state = 'open'",
                  (both,))["t"]
    wait = max(0, int(last or 0) - xc.ledger_time())
    print(f"waiting for the remaining escrows to expire (up to {wait // 60 + 1} min); "
          "the keeper cancels each one on the ledger and returns the refund to the pool")
    while db.one("SELECT count(*) AS n FROM allocations WHERE disaster_id = ANY(%s) AND state = 'open'",
                 (both,))["n"]:
        for item in keeper.sweep():
            print(f"    expired: {item['amount']} RLUSD back to {item['layer']}")
        time.sleep(3)
    print("donor positions after"); positions(ks)
    states = db.query("SELECT state, count(*) AS n, sum(amount) AS total FROM allocations "
                      "WHERE disaster_id = ANY(%s) GROUP BY state", (both,))
    print("  ", {r["state"]: (r["n"], str(r["total"])) for r in states})
    return 0


if __name__ == "__main__":
    sys.exit(main())

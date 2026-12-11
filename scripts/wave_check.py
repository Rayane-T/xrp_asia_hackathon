"""Check on a ledger that a donor layer can send several Batches at once (BATCH_WAVE), and
that two layers can work at the same time. Throwaway wallets, nothing stored, no secret printed.

  1. one Batch at a time, as before: 16 escrows, for the time to compare with
  2. one wave: 20 escrows in three Batches sent together
  3. a wave whose middle Batch cannot apply (one escrow to an account that does not exist):
     its 8 escrows are not created, the 12 others are, none twice, and the pool gets back
     what was not locked
  4. two layers at the same time, 16 escrows each

Usage:  python scripts/wave_check.py          # the network of .env; XRPL_NETWORK=local for a local node
Exit code 0 means every check passed. Takes about five minutes on Devnet.
"""
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xrpl.models.transactions import AccountSet, AccountSetAsfFlag, Payment, TrustSet  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from app import conditions, xrpl_client as xc  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.disburse import batch, escrow as esc, pool  # noqa: E402

RESULTS = []
WAVE = 8


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""), flush=True)


def specs(n: int, survivors, bad_at=None):
    now = xc.ledger_time()
    return [esc.EscrowSpec(Wallet.create().address if i == bad_at else survivors[i % len(survivors)].address,
                           Decimal(1 + i % 3), conditions.condition_hex(conditions.new_preimage()),
                           now + 3600, {"d": "WAVE-CHECK"}, window=3600)
            for i in range(n)]


def timed(fn):
    started = time.time()
    out = fn()
    return out, time.time() - started


def main() -> int:
    s = get_settings()
    print(f"network: {s.network}  node: {s.rpc_url}")
    print("setting up issuer, programme, two donor layers, three survivors", flush=True)
    issuer, programme, donor_a, donor_b, *survivors = (xc.fund_new_wallet() for _ in range(7))
    for flag in (AccountSetAsfFlag.ASF_DEFAULT_RIPPLE, AccountSetAsfFlag.ASF_ALLOW_TRUSTLINE_LOCKING,
                 AccountSetAsfFlag.ASF_ALLOW_TRUSTLINE_CLAWBACK):
        xc.submit(AccountSet(account=issuer.address, set_flag=flag), issuer)
    for holder in (donor_a, donor_b, *survivors):
        xc.submit(TrustSet(account=holder.address, limit_amount=xc.rlusd(issuer.address, "1000000")), holder)
    vault_id = pool.create_vault(programme, issuer.address)
    for donor, objects in ((donor_a, 80), (donor_b, 20)):
        xc.submit(Payment(account=issuer.address, destination=donor.address,
                          amount=xc.rlusd(issuer.address, "1000")), issuer)
        pool.deposit(donor, vault_id, issuer.address, "1000")
        xc.top_up(donor, objects)  # each open escrow locks some XRP reserve

    def state(donor):
        p = pool.position(donor.address, issuer.address, vault_id)
        return p.in_vault, p.loose, len(esc.open_escrows(donor.address))

    def create(donor, wanted, wave):
        return batch.fund_and_create(donor, issuer.address, wanted, vault_id, mode="escrows", wave=wave)

    locked_a, open_a = Decimal(0), 0

    print("1. one Batch at a time, as before (16 escrows)", flush=True)
    wanted = specs(16, survivors)
    results, before = timed(lambda: create(donor_a, wanted, 1))
    locked_a += sum(w.amount for w, r in zip(wanted, results) if r["ok"])
    open_a += sum(1 for r in results if r["ok"])
    check("16 escrows created", all(r["ok"] for r in results), f"{before:.0f} s, {before / 16:.1f} s per escrow")

    print(f"2. one wave of {WAVE}: 20 escrows in three Batches sent together", flush=True)
    wanted = specs(20, survivors)
    results, wave_time = timed(lambda: create(donor_a, wanted, WAVE))
    locked_a += sum(w.amount for w, r in zip(wanted, results) if r["ok"])
    open_a += sum(1 for r in results if r["ok"])
    check("20 escrows created", all(r["ok"] for r in results),
          f"{wave_time:.0f} s, {wave_time / 20:.1f} s per escrow")
    check("three Batches, every escrow with its own sequence",
          len({r["batch_hash"] for r in results}) == 3 and len({r["sequence"] for r in results}) == 20)
    by_sequence = {e["Sequence"]: e for e in esc.open_escrows(donor_a.address) if "Sequence" in e}
    if by_sequence:  # each result names the escrow of its own spec
        check("each escrow has the destination and the condition asked for", all(
            by_sequence.get(r["sequence"], {}).get("Destination") == w.destination
            and by_sequence.get(r["sequence"], {}).get("Condition") == w.condition
            for w, r in zip(wanted, results)))
    in_vault, loose, count = state(donor_a)
    check("the pool gave exactly what is locked, nothing loose",
          in_vault == 1000 - locked_a and loose == 0 and count == open_a,
          f"in_vault={in_vault} loose={loose} escrows={count}")

    print("3. a wave whose middle Batch cannot apply (this waits for the Batches behind it to expire)", flush=True)
    wanted = specs(20, survivors, bad_at=9)
    results, bad_time = timed(lambda: create(donor_a, wanted, WAVE))
    ok = [r["ok"] for r in results]
    locked_a += sum(w.amount for w, r in zip(wanted, results) if r["ok"])
    open_a += sum(ok)
    check("the 8 escrows of the impossible Batch are not created, the 12 others are",
          ok == [True] * 8 + [False] * 8 + [True] * 4, f"{sum(ok)} created in {bad_time:.0f} s")
    in_vault, loose, count = state(donor_a)
    check("no escrow twice, and what was not locked is back in the pool",
          in_vault == 1000 - locked_a and loose == 0 and count == open_a,
          f"in_vault={in_vault} loose={loose} escrows={count}")

    print("4. two layers at the same time, 16 escrows each", flush=True)
    wanted_a, wanted_b = specs(16, survivors), specs(16, survivors)
    out = {}

    def run(name, donor, wanted):
        try:
            out[name] = create(donor, wanted, WAVE)
        except Exception as exc:
            out[name] = exc

    def both():
        threads = [threading.Thread(target=run, args=("a", donor_a, wanted_a)),
                   threading.Thread(target=run, args=("b", donor_b, wanted_b))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    _, pair_time = timed(both)
    fine = all(isinstance(out[k], list) and all(r["ok"] for r in out[k]) for k in ("a", "b"))
    check("32 escrows created by two layers working together", fine,
          f"{pair_time:.0f} s, {pair_time / 32:.1f} s per escrow"
          if fine else "; ".join(str(out[k])[:120] for k in ("a", "b") if not isinstance(out[k], list)))
    if fine:
        locked_a += sum(w.amount for w in wanted_a)
        open_a += 16
        a, b = state(donor_a), state(donor_b)
        check("both pools gave exactly what is locked, nothing loose",
              a == (1000 - locked_a, 0, open_a) and b == (1000 - sum(w.amount for w in wanted_b), 0, 16),
              f"A in_vault={a[0]} loose={a[1]} escrows={a[2]}; B in_vault={b[0]} loose={b[1]} escrows={b[2]}")

    failed = [n for n, good in RESULTS if not good]
    print()
    if failed:
        print(f"RESULT: {len(failed)} of {len(RESULTS)} checks FAILED. Keep BATCH_WAVE=1.")
        return 1
    print(f"RESULT: all {len(RESULTS)} checks passed.")
    print(f"  one at a time {before / 16:.1f} s per escrow; in waves {wave_time / 20:.1f} s; "
          f"two layers in waves {pair_time / 32:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())

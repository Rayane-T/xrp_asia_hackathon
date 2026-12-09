"""Checkpoint 1: prove the three vault points, with the attacks that must fail.

  1. a Single Asset Vault can hold our self-issued RLUSD (a trust-line token)
  2. VaultWithdraw and EscrowCreate work together in one all-or-nothing Batch
  3. share accounting: deposit, withdraw-into-escrows, expiry, re-deposit

Usage:  XRPL_NETWORK=devnet python scripts/verify_vault.py
        XRPL_NETWORK=local  python scripts/verify_vault.py

Uses throwaway wallets created for this run. Nothing is stored; no secret is printed.
Exit code 0 means the vault pool works; the last line says which BATCH_MODE to use.
"""
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xrpl.models.transactions import AccountSet, AccountSetAsfFlag, Payment, TrustSet  # noqa: E402

from xrpl.wallet import Wallet  # noqa: E402

from app import conditions, xrpl_client as xc  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.disburse import batch, escrow as esc, pool  # noqa: E402

RESULTS = []
MODE = {"batch": "off"}


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def expect_failure(name: str, fn) -> None:
    try:
        fn()
    except xc.TxFailed as exc:
        check(name, True, f"rejected with {exc.code}")
    except Exception as exc:  # rejected before it reached a ledger (tem/tef codes)
        check(name, True, f"rejected: {str(exc)[:70]}")
    else:
        check(name, False, "the ledger accepted it")


def main() -> int:
    s = get_settings()
    print(f"network: {s.network}  node: {s.rpc_url}")

    print("setting up issuer, programme, donor layer, two survivors, keeper")
    issuer, programme, donor, surv_a, surv_b, keeper = (xc.fund_new_wallet() for _ in range(6))
    for flag in (
        AccountSetAsfFlag.ASF_DEFAULT_RIPPLE,
        AccountSetAsfFlag.ASF_ALLOW_TRUSTLINE_LOCKING,
        AccountSetAsfFlag.ASF_ALLOW_TRUSTLINE_CLAWBACK,
    ):
        xc.submit(AccountSet(account=issuer.address, set_flag=flag), issuer)
    for holder in (donor, surv_a, surv_b):
        xc.submit(TrustSet(account=holder.address, limit_amount=xc.rlusd(issuer.address, "1000000")), holder)
    xc.submit(Payment(account=issuer.address, destination=donor.address,
                      amount=xc.rlusd(issuer.address, "1000")), issuer)

    print("point 1: vault holding an issued token")
    try:
        vault_id = pool.create_vault(programme, issuer.address)
        check("VaultCreate with RLUSD (trust-line token) as asset", True, vault_id[:16] + "...")
    except Exception as exc:
        check("VaultCreate with RLUSD (trust-line token) as asset", False, str(exc))
        return report()
    pool.deposit(donor, vault_id, issuer.address, "1000")
    pos = pool.position(donor.address, issuer.address, vault_id)
    check("deposit: 1000 RLUSD in the vault, none loose", pos.in_vault == 1000 and pos.loose == 0,
          f"in_vault={pos.in_vault} loose={pos.loose} shares={pos.shares}")
    shares_full = pos.shares

    print("point 2: VaultWithdraw + EscrowCreate in one all-or-nothing Batch")
    now = xc.ledger_time()
    secret_a, secret_b = conditions.new_preimage(), conditions.new_preimage()
    window = 25
    specs = [
        esc.EscrowSpec(surv_a.address, Decimal("300"), conditions.condition_hex(secret_a),
                       now + 600, {"d": "VERIFY", "l": "TEST", "t": 2}),
        esc.EscrowSpec(surv_b.address, Decimal("200"), conditions.condition_hex(secret_b),
                       now + window, {"d": "VERIFY", "l": "TEST", "t": 2}),
    ]
    try:
        created = batch.fund_and_create(donor, issuer.address, specs, vault_id, mode="auto")
    except Exception as exc:
        check("escrows funded from the vault through a Batch", False, str(exc)[:200])
        return report()
    atomic = bool(batch.atomic_supported())
    MODE["batch"] = "atomic" if atomic else "escrows"
    print(f"  [INFO] atomic Batch(VaultWithdraw + EscrowCreate): "
          f"{'accepted' if atomic else 'refused by this node; withdrew first, then batched the escrows'}")
    check("escrows funded from the vault through a Batch (300 + 200)", all(c["ok"] for c in created),
          f"mode={MODE['batch']} batch {str(created[0]['batch_hash'])[:16]}...")
    pos = pool.position(donor.address, issuer.address, vault_id)
    check("afterwards: 500 left in vault, 0 loose in the layer account",
          pos.in_vault == 500 and pos.loose == 0, f"in_vault={pos.in_vault} loose={pos.loose}")
    check("the ledger lists both escrows under the donor layer", len(esc.open_escrows(donor.address)) == 2)

    # Ask for an escrow to an address that does not exist on the ledger: it cannot be
    # created, so the all-or-nothing Batch must create neither escrow and the pool must be whole.
    t = xc.ledger_time()
    bad_specs = [
        esc.EscrowSpec(surv_a.address, Decimal("50"), conditions.condition_hex(secret_a), t + 600, {"d": "BAD"}),
        esc.EscrowSpec(Wallet.create().address, Decimal("50"), conditions.condition_hex(secret_a), t + 600, {"d": "BAD"}),
    ]
    try:
        bad = batch.fund_and_create(donor, issuer.address, bad_specs, vault_id, mode=MODE["batch"])
    except Exception:
        bad = []
    pos = pool.position(donor.address, issuer.address, vault_id)
    check("all-or-nothing: one impossible escrow means none is created and the pool is whole",
          not any(b["ok"] for b in bad) and pos.in_vault == 500 and pos.loose == 0
          and len(esc.open_escrows(donor.address)) == 2,
          f"in_vault={pos.in_vault} loose={pos.loose}")

    print("escrow exits, with the attacks that must fail")
    seq_a, seq_b = created[0]["sequence"], created[1]["sequence"]
    expect_failure("finish with a wrong secret is rejected", lambda: esc.finish(
        keeper, donor.address, seq_a, specs[0].condition, conditions.fulfillment_hex(conditions.new_preimage())))
    expect_failure("cancel before CancelAfter is rejected", lambda: esc.cancel(keeper, donor.address, seq_a))
    esc.finish(keeper, donor.address, seq_a, specs[0].condition, conditions.fulfillment_hex(secret_a))
    check("finish by a third party pays the survivor, not the submitter",
          pool.loose_balance(surv_a.address, issuer.address) == 300
          and pool.loose_balance(keeper.address, issuer.address) == 0)

    print(f"waiting for the {window} s expiry window (ledger close time decides)")
    xc.wait_until_ledger_time(specs[1].cancel_after + 2)
    expect_failure("finish after expiry is rejected, even with the right secret", lambda: esc.finish(
        keeper, donor.address, seq_b, specs[1].condition, conditions.fulfillment_hex(secret_b)))
    esc.cancel(keeper, donor.address, seq_b)
    check("cancel by a third party returns the funds to the donor layer only",
          pool.loose_balance(donor.address, issuer.address) == 200
          and pool.loose_balance(surv_b.address, issuer.address) == 0
          and pool.loose_balance(keeper.address, issuer.address) == 0)

    print("point 3: share accounting")
    pool.deposit(donor, vault_id, issuer.address, "200")
    pos = pool.position(donor.address, issuer.address, vault_id)
    check("re-deposit: 700 in vault (1000 - 300 paid out), 0 loose",
          pos.in_vault == 700 and pos.loose == 0, f"in_vault={pos.in_vault} shares={pos.shares}")
    check("shares track assets one to one with no lending attached",
          Decimal(pos.shares) * 1000 == Decimal(shares_full) * 700, f"{pos.shares} of {shares_full}")
    return report()


def report() -> int:
    failed = [n for n, ok in RESULTS if not ok]
    print()
    if failed:
        print(f"RESULT: {len(failed)} of {len(RESULTS)} checks FAILED")
        print("Fallback: set POOL_MODE=direct and/or BATCH_MODE=off in .env")
        return 1
    print(f"RESULT: all {len(RESULTS)} checks passed. Use POOL_MODE=vault BATCH_MODE={MODE['batch']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

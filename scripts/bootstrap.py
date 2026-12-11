"""Create or repair everything the system needs on the ledger. Safe to run again.

Devnet can be reset without notice. After a reset, run this once and the whole
set-up is rebuilt: accounts, issuer flags, trust lines, donor funding, the vault,
and one wallet per registered household.

Usage:  python scripts/bootstrap.py [--survivors N]
"""
import argparse
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xrpl.models.requests import AccountInfo, AccountLines  # noqa: E402
from xrpl.models.transactions import AccountSet, AccountSetAsfFlag, Payment, TrustSet  # noqa: E402
from xrpl.utils import xrp_to_drops  # noqa: E402
from xrpl.wallet import Wallet  # noqa: E402

from app import db, registry, xrpl_client as xc  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.disburse import pool  # noqa: E402
from app.oracle import attest, council, intake  # noqa: E402
from app.rules import engine as rules_engine  # noqa: E402
from app.secrets_store import KeyStore  # noqa: E402

SYSTEM_ACCOUNTS = ["Issuer", "Programme", "DonorNational", "DonorPrefecture", "DonorNGO",
                   "Keeper", "IdentityBridge", "OracleCommittee", "HoldCouncil", "Delegate", "Funder", "Collector",
                   "DonorCommunity", "Philanthropist"]
DONOR_FUNDING = {"DonorNational": "100000", "DonorPrefecture": "30000", "DonorNGO": "20000"}
TRUST_LIMIT = "1000000000"
DONOR_ESCROW_CAPACITY = 200

# asfDefaultRipple, asfAllowTrustLineLocking (token escrow), asfAllowTrustLineClawback.
# Clawback can only be enabled while the issuer owns nothing, so flags come first.
ISSUER_FLAGS = [(AccountSetAsfFlag.ASF_ALLOW_TRUSTLINE_CLAWBACK, 0x80000000),
                (AccountSetAsfFlag.ASF_DEFAULT_RIPPLE, 0x00800000),
                (AccountSetAsfFlag.ASF_ALLOW_TRUSTLINE_LOCKING, 0x40000000)]


def log(msg: str) -> None:
    print(msg, flush=True)


def ensure_account(ks: KeyStore, name: str) -> Wallet:
    if ks.has(name) and xc.account_exists(ks.address(name)):
        return ks.wallet(name)
    wallet = xc.fund_new_wallet()
    ks.put(name, wallet)
    log(f"  created {name} {wallet.address}")
    return wallet


def account_flags(address: str) -> int:
    return xc.client().request(AccountInfo(account=address, ledger_index="validated")).result[
        "account_data"]["Flags"]


def has_trust_line(address: str, issuer: str) -> bool:
    lines = xc.client().request(
        AccountLines(account=address, peer=issuer, ledger_index="validated")).result.get("lines", [])
    return any(line["currency"] == xc.currency_hex("RLUSD") for line in lines)


def ensure_trust_line(wallet: Wallet, issuer: str) -> None:
    if not has_trust_line(wallet.address, issuer):
        xc.submit(TrustSet(account=wallet.address, limit_amount=xc.rlusd(issuer, TRUST_LIMIT)), wallet)


def survivor_xrp() -> int:
    """Enough XRP for the base reserve, a trust line and some fees on this network."""
    info = xc.request("server_info")["info"]["validated_ledger"]
    return int(info["reserve_base_xrp"] + 4 * info["reserve_inc_xrp"] + 2)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--survivors", type=int, default=None, help="limit the number of household wallets")
    args = parser.parse_args()
    settings = get_settings()
    ks = KeyStore()
    log(f"network: {settings.network}  node: {settings.rpc_url}")
    if settings.database_url:
        db.require()  # before any ledger transaction, so a run is never left half done
        registry.require_current()

    log("accounts")
    wallets = {name: ensure_account(ks, name) for name in SYSTEM_ACCOUNTS}
    issuer = wallets["Issuer"]

    log("issuer flags")
    flags = account_flags(issuer.address)
    for asf, lsf in ISSUER_FLAGS:
        if not flags & lsf:
            xc.submit(AccountSet(account=issuer.address, set_flag=asf), issuer)

    log("oracle committee: signer list 2 of 3, master key disabled")
    attest.setup_committee(ks)

    members, quorum, _ = council.config(rules_engine.load_rules(settings.rules_path))
    log(f"hold council: signer list {quorum} of {len(members)} ({', '.join(m.name for m in members)}), "
        "master key disabled")
    attest.setup_council(ks, rules_engine.load_rules(settings.rules_path))

    made = intake.ensure_keys(ks, rules_engine.load_rules(settings.rules_path))
    log(f"field agents: signing keys, no ledger account ({', '.join(made) if made else 'all present'})")

    log("donor layers: trust lines, RLUSD, vault")
    vault_id = ks.meta("vault_id")
    if settings.pool_mode == "vault":
        try:
            if vault_id:
                pool.vault_object(vault_id)
        except RuntimeError:
            vault_id = None  # the network was reset
        if not vault_id:
            vault_id = pool.create_vault(wallets["Programme"], issuer.address)
            ks.set_meta("vault_id", vault_id)
            log(f"  created vault {vault_id}")
    else:
        vault_id = None
        ks.set_meta("vault_id", "")
    ks.set_meta("issuer", issuer.address)

    ensure_trust_line(wallets["Collector"], issuer.address)  # fraud scenario only
    for name, amount in DONOR_FUNDING.items():
        layer = wallets[name]
        # Every open escrow locks XRP reserve on its owner: keep room for a few hundred.
        xc.top_up(layer, DONOR_ESCROW_CAPACITY)
        ensure_trust_line(layer, issuer.address)
        pos = pool.position(layer.address, issuer.address, vault_id)
        if pos.loose + pos.in_vault == 0:
            # First funding only. A real donor would send its own RLUSD here.
            xc.submit(Payment(account=issuer.address, destination=layer.address,
                              amount=xc.rlusd(issuer.address, amount)), issuer)
            pos = pool.position(layer.address, issuer.address, vault_id)
        if vault_id and pos.loose > 0:
            pool.deposit(layer, vault_id, issuer.address, format(pos.loose.normalize(), "f"))
        pos = pool.position(layer.address, issuer.address, vault_id)
        log(f"  {name}: in vault {pos.in_vault}, loose {pos.loose}")

    # The community layer starts empty: private people fund it, at any time (app/disburse/gifts.py).
    # The Philanthropist account stands for a giver's own wallet in the demo.
    log("community layer: trust lines, room for escrows")
    xc.top_up(wallets["DonorCommunity"], DONOR_ESCROW_CAPACITY)
    ensure_trust_line(wallets["DonorCommunity"], issuer.address)
    ensure_trust_line(wallets["Philanthropist"], issuer.address)
    pos = pool.position(wallets["DonorCommunity"].address, issuer.address, vault_id)
    log(f"  DonorCommunity: in vault {pos.in_vault}, loose {pos.loose}")

    if settings.database_url:
        log("registry and household wallets")
        total = registry.seed()
        rows = db.query("SELECT id, wallet_address FROM households ORDER BY id")
        if args.survivors:
            rows = rows[: args.survivors]
        amount = survivor_xrp()
        funder = wallets["Funder"]
        made = 0
        for row in rows:
            name = f"Household-{row['id']}"
            if ks.has(name) and xc.account_exists(ks.address(name)):
                wallet = ks.wallet(name)
            else:
                wallet = Wallet.create()
                if settings.network == "devnet":
                    balance = int(xc.client().request(AccountInfo(account=funder.address)).result[
                        "account_data"]["Balance"])
                    if balance < int(xrp_to_drops(amount + 5)):
                        funder = xc.fund_new_wallet()
                        ks.put("Funder", funder)
                    xc.submit(Payment(account=funder.address, destination=wallet.address,
                                      amount=xrp_to_drops(amount)), funder)
                else:
                    wallet = xc.fund_new_wallet(amount)
                ks.put(name, wallet)
                made += 1
            ensure_trust_line(wallet, issuer.address)
            if row["wallet_address"] != wallet.address:
                db.execute("UPDATE households SET wallet_address = %s WHERE id = %s",
                           (wallet.address, row["id"]))
        log(f"  {total} households in the registry, {len(rows)} with wallets ({made} new)")
        from app.needs import assess  # noqa: E402  (needs the registry above)
        ran = assess.run(only_stale=True)
        log(f"need records: {ran['checked']} checked against their paragraph ({ran['flagged']} flagged), "
            f"{ran['skipped']} already up to date" + (f", hashes anchored in {ran['anchor']}" if ran["anchor"] else ""))
    else:
        log("DATABASE_URL not set: skipped the registry")

    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())

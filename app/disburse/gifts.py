"""Gifts from private people: the community layer of the pool.

The three institutional donors fund what the rules give. Anyone else can give too, at any
time, by sending RLUSD to the community account. A gift is an ordinary Payment, so it needs
no agreement with the operator; its relief/v1 memo may name a disaster, and a ward of it:

    {"p": "gift", "d": "<disaster id>", "z": "<zone code>", "n": "<public name>"}

Every gift is deposited in the same vault as the other layers and then shared out:

  * a gift that names a disaster is shared at once among the households of the wards that
    disaster paid (or of the one ward it names), days or months after the storm. Each share
    is an escrow like any other: same identity check to claim it, its own spending window;
  * an open gift waits in the pool and is shared at the next disaster, with whatever came
    back unclaimed from earlier gifts.

A share is in proportion to the household's size and to the damage tier of its ward, both
from the published rules, and one household never holds more than `community.household_cap`
from gifts for one disaster. What is not shared stays in the pool as an open gift. An
unclaimed share returns to the community layer at expiry, never to the operator.

The ledger is the record: the gifts table is rebuilt from the community account's
transactions, and scripts/audit.py checks the layer from the ledger alone.
"""
from __future__ import annotations

import logging
import re
from decimal import ROUND_DOWN, Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from xrpl.models.transactions import Payment

from app import conditions, db, xrpl_client as xc
from app.config import get_settings
from app.disburse import pool
from app.rules import engine as rules_engine
from app.secrets_store import KeyStore, encrypt

log = logging.getLogger(__name__)

LAYER = "COMMUNITY"
OPEN_TRANCHE = 1000  # stage numbers of the community layer start here, far above any review
GIVER = "Philanthropist"  # demo only: stands for the wallet of a private giver
CENT = Decimal("0.01")
NAME_RE = re.compile(r"[^\w .,'&-]", re.UNICODE)
MAX_NAME = 40


def config(rules: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The community layer as the rules publish it, or None when the rules have none."""
    cfg = rules.get("community")
    return dict(cfg) if cfg else None


def clean_name(name: Any) -> str:
    """The name a giver chose to show. It goes on a public ledger: short, plain characters only."""
    return NAME_RE.sub("", str(name or "")).strip()[:MAX_NAME]


def shares(budget: Decimal, households: Sequence[Tuple[int, Decimal, Decimal]],
           min_share: Decimal) -> Dict[int, Decimal]:
    """Split `budget` among households, each given as (id, weight, room under the cap).

    In proportion to the weights; a household whose share would pass its room gets its room
    and the rest is split again among the others. Rounded down to the cent, so the shares
    never add up to more than the budget. A share below `min_share` is not paid at all.
    """
    out: Dict[int, Decimal] = {}
    left = Decimal(budget)
    open_ = [(i, Decimal(w), Decimal(room)) for i, w, room in households if w > 0 and room > 0]
    while open_ and left > 0:
        total = sum(w for _, w, _ in open_)
        capped = [(i, w, room) for i, w, room in open_ if left * w / total >= room]
        if not capped:
            for i, w, _ in open_:
                out[i] = (left * w / total).quantize(CENT, rounding=ROUND_DOWN)
            break
        for i, _, room in capped:
            out[i] = room.quantize(CENT, rounding=ROUND_DOWN)
            left -= out[i]
        done = {i for i, _, _ in capped}
        open_ = [h for h in open_ if h[0] not in done]
    return {i: amount for i, amount in out.items() if amount >= min_share and amount > 0}


def _community(ks: KeyStore, rules: Mapping[str, Any]) -> Optional[str]:
    cfg = config(rules)
    return cfg["account"] if cfg and ks.has(cfg["account"]) else None


def available(ks: KeyStore, account: str) -> Decimal:
    """What the community layer can pay now: its share of the vault (its balance without a vault)."""
    vault_id = ks.meta("vault_id") or None
    position = pool.position(ks.address(account), ks.meta("issuer"), vault_id)
    return (position.in_vault if vault_id else position.loose).quantize(CENT, rounding=ROUND_DOWN)


# ------------------------------------------------------------------ receiving
def _incoming(address: str, issuer: str, since_ledger: int) -> List[Dict[str, Any]]:
    """Validated payments of the relief token to the community account, oldest first."""
    out, marker = [], None
    code = xc.currency_hex("RLUSD")
    while True:
        params: Dict[str, Any] = {"account": address, "forward": True, "limit": 200, "api_version": 2,
                                  "ledger_index_min": since_ledger}
        if marker:
            params["marker"] = marker
        page = xc.request("account_tx", **params)
        for entry in page["transactions"]:
            tx, meta = entry.get("tx_json", {}), entry.get("meta", {})
            delivered = meta.get("delivered_amount") if isinstance(meta, dict) else None
            if (entry.get("validated") and tx.get("TransactionType") == "Payment"
                    and tx.get("Destination") == address and meta.get("TransactionResult") == "tesSUCCESS"
                    and isinstance(delivered, dict) and delivered.get("issuer") == issuer
                    and delivered.get("currency") == code):
                out.append({**tx, "hash": entry["hash"], "delivered": Decimal(delivered["value"]),
                            "ledger_index": int(entry.get("ledger_index") or tx.get("ledger_index") or 0)})
        marker = page.get("marker")
        if not marker:
            return out


def _record(tx: Dict[str, Any]) -> Optional[dict]:
    """Write one gift, once. The earmark is kept only if it names a disaster this system paid."""
    memo = next((m for m in xc.decode_memos(tx) if isinstance(m, dict) and m.get("p") == "gift"), {})
    disaster, zone, note = memo.get("d"), memo.get("z"), ""
    amount = tx["delivered"].quantize(CENT, rounding=ROUND_DOWN)
    if amount <= 0:
        return None
    with db.connect() as conn:
        if disaster is not None:
            paid = {r["zone_code"] for r in conn.execute(
                "SELECT zone_code FROM zone_scores WHERE disaster_id = %s AND tier >= 1", (str(disaster),))}
            if not paid:
                disaster, zone, note = None, None, "names a disaster this programme did not pay: kept as an open gift"
            elif zone is not None and str(zone) not in paid:
                zone, note = None, "names a ward this disaster did not pay: shared among all its wards"
        else:
            zone = None
        return conn.execute(
            "INSERT INTO gifts (tx_hash, ledger_index, donor_address, donor_name, amount, disaster_id, "
            "zone_code, note) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (tx_hash) DO NOTHING RETURNING *",
            (tx["hash"], tx["ledger_index"], tx["Account"], clean_name(memo.get("n")), amount,
             None if disaster is None else str(disaster), None if zone is None else str(zone), note),
        ).fetchone()


def intake() -> List[Dict[str, Any]]:
    """Read new gifts from the ledger, put them in the pool and share out the earmarked ones.

    Called by the keeper on every round and right after a gift made from the dashboard. Safe
    to call from several places at once: a gift is recorded once (its hash is unique) and one
    caller only shares it out.
    """
    settings = get_settings()
    rules = rules_engine.load_rules(settings.rules_path)
    ks = KeyStore()
    account = _community(ks, rules)
    if account is None:
        return []
    address, issuer, vault_id = ks.address(account), ks.meta("issuer"), ks.meta("vault_id") or None
    last = db.one("SELECT COALESCE(max(ledger_index), -1) AS n FROM gifts")["n"]
    for tx in _incoming(address, issuer, int(last)):
        gift = _record(tx)
        if gift:
            name = gift["donor_name"] or "A private giver"
            target = f" for {gift['disaster_id']}" + (f", {gift['zone_code']}" if gift["zone_code"] else "") \
                if gift["disaster_id"] else ""
            db.execute("INSERT INTO notifications (audience, kind, body, tx_hash) VALUES (%s, 'gift', %s, %s)",
                       (f"donor:{LAYER}", f"{name} gave {gift['amount']} RLUSD{target}", gift["tx_hash"]))
    if not db.one("SELECT 1 AS x FROM gifts WHERE state = 'received' LIMIT 1"):
        return []
    with db.advisory_lock(f"layer:{address}"):
        deposit_hash = None
        loose = pool.loose_balance(address, issuer)
        if vault_id and loose > 0:
            deposit_hash = pool.deposit(ks.wallet(account), vault_id, issuer, format(loose.normalize(), "f"))
        pooled = db.query("UPDATE gifts SET state = 'pooled', deposit_hash = %s, updated_at = now() "
                          "WHERE state = 'received' RETURNING *", (deposit_hash,))
    out = []
    for gift in sorted(pooled, key=lambda g: g["id"]):
        cfg = config(rules) or {}
        if gift["disaster_id"] is None or gift["amount"] < Decimal(str(cfg.get("min_gift", 0))):
            out.append({"gift": gift["id"], "amount": gift["amount"], "open": True})
            continue
        claimed = db.one("UPDATE gifts SET state = 'distributing', updated_at = now() "
                         "WHERE id = %s AND state = 'pooled' RETURNING id", (gift["id"],))
        if not claimed:
            continue
        summary: Dict[str, Any] = {"created": 0, "amount": Decimal(0)}
        try:
            summary = distribute(gift["disaster_id"], zone=gift["zone_code"], budget=gift["amount"],
                                 tranche=OPEN_TRANCHE + gift["id"], gift_hash=gift["tx_hash"])
        except Exception:  # the money is safe in the pool: it is shared as an open gift later
            log.exception("gift %s was not shared out", gift["id"])
        db.execute("UPDATE gifts SET state = 'distributed', distributed = %s, escrows = %s, updated_at = now() "
                   "WHERE id = %s", (summary["amount"], summary["created"], gift["id"]))
        out.append({"gift": gift["id"], "amount": gift["amount"], "escrows": summary["created"],
                    "distributed": summary["amount"]})
    return out


# ------------------------------------------------------------------ sharing out
def distribute(disaster_id: str, zone: Optional[str] = None, budget: Optional[Decimal] = None,
               tranche: int = OPEN_TRANCHE, gift_hash: str = "") -> Dict[str, Any]:
    """Share community money among the households of a disaster's paid wards, as escrows.

    `budget` is at most what the community layer holds in the pool; None means all of it.
    Idempotent per (disaster, stage): a second call for the same gift creates nothing.
    """
    from app.disburse import engine  # the engine imports this module for open gifts

    settings = get_settings()
    rules = rules_engine.load_rules(settings.rules_path)
    cfg = config(rules)
    ks = KeyStore()
    nothing = {"disaster": disaster_id, "households": 0, "created": 0, "failed": 0, "layers": {},
               "amount": Decimal(0)}
    if cfg is None or not ks.has(cfg["account"]):
        return nothing
    account = cfg["account"]
    held = available(ks, account)
    budget = held if budget is None else min(Decimal(budget), held)
    min_share = Decimal(str(cfg["min_share"]))
    if budget < min_share:
        return nothing
    cap = Decimal(str(cfg["household_cap"]))
    now = xc.ledger_time()
    window = cfg["window"]
    seconds = int(window["demo_seconds"]) if rules.get("demo_time_scale") else int(window["real_days"]) * 86400
    multiplier = {int(t["tier"]): Decimal(str(t["multiplier"])) for t in rules["tiers"]}

    pending: List[dict] = []
    with db.connect() as conn:
        disaster = conn.execute("SELECT * FROM disasters WHERE id = %s", (disaster_id,)).fetchone()
        if disaster is None:
            return nothing
        if conn.execute("SELECT 1 AS x FROM allocations WHERE disaster_id = %s AND layer = %s AND tranche = %s "
                        "LIMIT 1", (disaster_id, LAYER, tranche)).fetchone():
            return {**nothing, "already_run": True}
        households = conn.execute(
            "SELECT h.*, zs.tier FROM households h JOIN zone_scores zs ON zs.zone_code = h.zone_code "
            "AND zs.disaster_id = %s WHERE zs.tier >= 1 AND h.status = 'active' AND h.wallet_address IS NOT NULL "
            "AND (%s::text IS NULL OR h.zone_code = %s) ORDER BY h.id FOR UPDATE OF h",
            (disaster_id, zone, zone)).fetchall()
        holds = {r["household_id"]: Decimal(r["total"]) for r in conn.execute(
            "SELECT household_id, sum(amount) AS total FROM allocations WHERE disaster_id = %s AND layer = %s "
            "AND state IN ('pending', 'open', 'released') GROUP BY household_id", (disaster_id, LAYER))}
        split = shares(budget, [(h["id"], rules_engine.household_factor(h["members"], rules) * multiplier[h["tier"]],
                                 cap - holds.get(h["id"], Decimal(0))) for h in households], min_share)
        for h in households:
            amount = split.get(h["id"])
            if not amount:
                continue
            preimage = conditions.new_preimage()
            row = conn.execute(
                "INSERT INTO allocations (disaster_id, household_id, layer, owner_address, destination, "
                "amount, tier, condition, preimage_enc, cancel_after, tranche) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (disaster_id, household_id, layer, tranche) DO NOTHING RETURNING *",
                (disaster_id, h["id"], LAYER, ks.address(account), h["wallet_address"], amount, h["tier"],
                 conditions.condition_hex(preimage), encrypt(preimage), now + seconds, tranche)).fetchone()
            if row is None:
                continue
            row["_note"] = " (a gift from private givers)"
            row["_memo"] = {"d": disaster_id, "l": LAYER, "p": "solidarity", "z": h["zone_code"], "tr": tranche,
                            "h": h["household_hash"], "t": h["tier"], "use": ",".join(cfg.get("use", [])),
                            "att": disaster["attestation_hash"] or "", "sim": int(disaster["simulated"]),
                            **({"g": gift_hash} if gift_hash else {})}
            pending.append(row)
    summary = {**nothing, "households": len(households)}
    if pending:
        engine.fund({account: pending}, summary, now)
    summary["amount"] = db.one(
        "SELECT COALESCE(sum(amount), 0) AS t FROM allocations WHERE disaster_id = %s AND layer = %s "
        "AND tranche = %s AND state IN ('open', 'released')", (disaster_id, LAYER, tranche))["t"]
    if summary["created"]:
        db.execute("INSERT INTO notifications (audience, kind, body) VALUES ('coordinator', 'gift', %s)",
                   (f"{disaster_id}: {summary['amount']} RLUSD of private gifts shared among "
                    f"{summary['created']} households" + (f" of {zone}" if zone else ""),))
    return summary


def distribute_open(disaster_id: str) -> Dict[str, Any]:
    """Share every open gift at a disaster's first payment. Earmarked gifts never wait for this."""
    return distribute(disaster_id, tranche=OPEN_TRANCHE)


# ------------------------------------------------------------------ giving
def give(amount: Decimal | str, name: str = "", disaster_id: str = "", zone: str = "") -> str:
    """Demo: a private giver's wallet sends a gift. Returns the hash of the Payment.

    The giver account stands for anyone's wallet. It first receives the test RLUSD it gives
    (a real giver would bring their own), then pays the community account like anyone would.
    """
    rules = rules_engine.load_rules(get_settings().rules_path)
    ks = KeyStore()
    account = _community(ks, rules)
    if account is None or not ks.has(GIVER):
        raise RuntimeError("the community layer is not set up: run scripts/bootstrap.py")
    issuer, giver = ks.wallet("Issuer"), ks.wallet(GIVER)
    value = format(Decimal(amount).quantize(CENT, rounding=ROUND_DOWN).normalize(), "f")
    xc.submit(Payment(account=issuer.address, destination=giver.address,
                      amount=xc.rlusd(issuer.address, value)), issuer)
    memo = {"p": "gift", **({"n": clean_name(name)} if clean_name(name) else {}),
            **({"d": disaster_id} if disaster_id else {}), **({"z": zone} if disaster_id and zone else {})}
    result = xc.submit(Payment(account=giver.address, destination=ks.address(account),
                               amount=xc.rlusd(issuer.address, value), memos=[xc.memo(memo)]), giver)
    return result["hash"]


def add_funds(layer: str, account: str, amount: Decimal | str) -> str:
    """Demo: an institutional donor adds money to its layer of the pool, at any time.

    The issuer stands for the donor's own source of RLUSD. Outside the demo a donor sends
    RLUSD to its layer account and the keeper deposits it. Returns the hash of the deposit.
    """
    ks = KeyStore()
    issuer, wallet, vault_id = ks.wallet("Issuer"), ks.wallet(account), ks.meta("vault_id") or None
    value = format(Decimal(amount).quantize(CENT, rounding=ROUND_DOWN).normalize(), "f")
    with db.advisory_lock(f"layer:{wallet.address}"):
        paid = xc.submit(Payment(account=issuer.address, destination=wallet.address,
                                 amount=xc.rlusd(issuer.address, value)), issuer)
        tx_hash = pool.deposit(wallet, vault_id, issuer.address, value) if vault_id else paid["hash"]
    db.execute("INSERT INTO notifications (audience, kind, body, tx_hash) VALUES (%s, 'funded', %s, %s)",
               (f"donor:{layer}", f"{value} RLUSD added to the pool", tx_hash))
    return tx_hash

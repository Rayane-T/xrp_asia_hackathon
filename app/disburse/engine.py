"""Disbursement engine: from an attested disaster to one escrow per household per donor layer."""
from __future__ import annotations

import logging

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Set

from app import conditions, db, xrpl_client as xc
from app.config import get_settings
from app.disburse import batch, escrow as esc, pool
from app.fraud import precheck
from app.rules import engine as rules_engine
from app.secrets_store import KeyStore, encrypt

log = logging.getLogger(__name__)


def run(
    disaster_id: str,
    hazard: str,
    zone_scores: Mapping[str, float],
    attestation_hash: str = "",
    simulated: bool = False,
    revision: int = 1,
    pay_zones: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Create escrows for every eligible household. Idempotent per disaster.

    `pay_zones` limits a review to the zones whose tier it raised: the scores of every zone
    are recorded, but only households there can receive a top-up.

    Order matters for safety: the encrypted preimage is stored *before* the escrow is
    created, so an escrow can never exist on the ledger without its secret on file.
    """
    settings = get_settings()
    ks = KeyStore()
    issuer = ks.meta("issuer")
    vault_id = ks.meta("vault_id") or None
    rules = rules_engine.load_rules(settings.rules_path)
    now = xc.ledger_time()
    precheck.apply(rules)  # held and rejected households get no escrow

    with db.connect() as conn:
        first_time = conn.execute(
            "INSERT INTO disasters (id, hazard, attestation_hash, rules_hash, simulated) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING RETURNING id",
            (disaster_id, hazard, attestation_hash, rules_engine.rules_hash(settings.rules_path), simulated),
        ).fetchone()
        done = conn.execute("SELECT 1 AS x FROM allocations WHERE disaster_id = %s AND tranche = %s LIMIT 1",
                            (disaster_id, revision)).fetchone()
        if (first_time is None and revision == 1) or done:
            # One allocation pass per stage of a disaster. A second call must not hand out more
            # because a cap has freed up in the meantime; an interrupted pass is settled by the keeper.
            return {"disaster": disaster_id, "households": 0, "created": 0, "failed": 0, "layers": {},
                    "already_run": True}
        if revision > 1:
            if first_time is not None:
                raise PermissionError("a revision needs a first attestation of the same disaster")
            conn.execute("UPDATE disasters SET attestation_hash = %s WHERE id = %s", (attestation_hash, disaster_id))
        for zone, score in zone_scores.items():
            tier, _ = rules_engine.tier_for(score, rules)
            conn.execute(
                "INSERT INTO zone_scores (disaster_id, zone_code, score, tier) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (disaster_id, zone_code) DO UPDATE SET score = EXCLUDED.score, tier = EXCLUDED.tier",
                (disaster_id, zone, score, tier),
            )
        households = conn.execute(
            "SELECT * FROM households WHERE zone_code = ANY(%s) AND status = 'active' "
            "AND wallet_address IS NOT NULL ORDER BY id FOR UPDATE",  # two disasters at once: one cap, read once
            (list(zone_scores) if pay_zones is None else sorted(pay_zones & set(zone_scores)),),
        ).fetchall()

        # The latest check of each household's record: its hash goes into the escrow memo.
        checked = {r["id"]: r["transcript_hash"] for r in conn.execute(
            "SELECT id, transcript_hash FROM need_checks WHERE id = ANY(%s)",
            ([h["need_check"] for h in households if h["need_check"] is not None],)).fetchall()}

        pending: Dict[str, List[dict]] = defaultdict(list)  # donor account name -> allocation rows
        overlap = {"households": 0, "difference": 0, "covered": 0}  # households another running disaster already reached
        for h in households:
            taken = conn.execute(
                # Overlapping disasters are not paid twice: count what is being created, and what
                # is locked or was paid out by a grant whose spending window has not ended yet (an
                # escrow past its expiry can no longer be paid, even before the keeper cancels it).
                # The rules give this disaster's amount less that (app/rules/engine.py, allocate).
                "SELECT layer, COALESCE(sum(amount), 0) AS total FROM allocations "
                # A gift from private people is not a grant of the rules and changes none of them.
                "WHERE household_id = %s AND layer <> 'COMMUNITY' AND (state = 'pending' "
                "OR (state IN ('open', 'released') AND cancel_after > %s)) GROUP BY layer",
                (h["id"], now),
            ).fetchall()
            already = {r["layer"]: Decimal(r["total"]) for r in taken}
            own: Dict[str, Decimal] = {}
            if revision > 1:
                # A later stage tops up to what the revised score gives. What this disaster already
                # granted counts in full, claimed or not, and nothing is ever taken back.
                own = {r["layer"]: Decimal(r["total"]) for r in conn.execute(
                    "SELECT layer, COALESCE(sum(amount), 0) AS total FROM allocations "
                    "WHERE household_id = %s AND disaster_id = %s AND state <> 'failed' GROUP BY layer",
                    (h["id"], disaster_id)).fetchall()}
                running = {r["layer"]: Decimal(r["total"]) for r in conn.execute(
                    "SELECT layer, COALESCE(sum(amount), 0) AS total FROM allocations "
                    "WHERE household_id = %s AND disaster_id = %s AND (state = 'pending' "
                    "OR (state IN ('open', 'released') AND cancel_after > %s)) GROUP BY layer",
                    (h["id"], disaster_id, now)).fetchall()}
                already = {layer: total - running.get(layer, Decimal(0)) for layer, total in already.items()}
            household = rules_engine.Household(
                h["household_hash"], h["zone_code"], h["members"],
                tuple(h["conditions"] or ()), h["prior_disasters"])
            need = rules_engine.need_score(household, rules)  # arithmetic on the record, nothing else
            listed = sorted(c for c in set(household.conditions) if c in rules["needs"]["conditions"])
            overlapping = any(total > 0 for total in already.values())
            granted = 0
            for alloc in rules_engine.allocate(household, zone_scores[h["zone_code"]], rules, now, already):
                amount = alloc.amount - own.get(alloc.layer, Decimal(0))
                if amount <= 0:
                    continue  # the revised score gives no more than this household already got
                preimage = conditions.new_preimage()
                row = conn.execute(
                    "INSERT INTO allocations (disaster_id, household_id, layer, owner_address, destination, "
                    "amount, tier, condition, preimage_enc, cancel_after, tranche) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (disaster_id, household_id, layer, tranche) DO NOTHING RETURNING *",
                    (disaster_id, h["id"], alloc.layer, ks.address(alloc.account), h["wallet_address"],
                     amount, alloc.tier, conditions.condition_hex(preimage), encrypt(preimage),
                     alloc.cancel_after, revision),
                ).fetchone()
                if row is None:
                    continue  # already allocated for this disaster
                granted += 1
                row["_overlap"] = overlapping
                row["_memo"] = {
                    "d": disaster_id, "l": alloc.layer, "p": "base-grant" if revision == 1 else "top-up",
                    "z": h["zone_code"], **({"tr": revision} if revision > 1 else {}),
                    "h": h["household_hash"], "t": alloc.tier, "use": ",".join(alloc.use),
                    "att": attestation_hash, "sim": int(simulated),
                    # The need score the amount was computed with, the conditions it is made of
                    # (codes of rules.yaml) and the hash of the latest check of that record.
                    "n": need, "nc": ",".join(listed),
                    **({"na": checked[h["need_check"]]} if h["need_check"] in checked else {}),
                }
                pending[alloc.account].append(row)
            if overlapping and rules_engine.tier_for(zone_scores[h["zone_code"]], rules)[0]:
                overlap["households"] += 1
                overlap["difference" if granted else "covered"] += 1
                if not granted and revision == 1:
                    conn.execute(
                        "INSERT INTO notifications (audience, kind, body) VALUES (%s, 'overlap', %s)",
                        (f"household:{h['id']}", f"{disaster_id} also reached your area. The aid you already hold "
                         "from another disaster covers what it gives you: nothing is paid twice."))
        if overlap["households"] and revision == 1:
            conn.execute(
                "INSERT INTO notifications (audience, kind, body) VALUES ('coordinator', 'overlap', %s)",
                (f"{disaster_id}: {overlap['households']} households already held aid from another running "
                 f"disaster. {overlap['difference']} receive the difference, {overlap['covered']} are already "
                 "covered and receive nothing more.",))

    summary = {"disaster": disaster_id, "households": len(households), "created": 0, "failed": 0, "layers": {},
               "overlap": overlap}
    fund(pending, summary, now)
    if revision == 1:
        # Open gifts from private people wait in the community layer for the next disaster.
        # Their share-out never stands in the way of the grants the rules give.
        try:
            from app.disburse import gifts

            summary["community"] = gifts.distribute_open(disaster_id)
        except Exception:
            log.exception("%s: open gifts were not shared out", disaster_id)
    return summary


def fund(pending: Mapping[str, List[dict]], summary: Dict[str, Any], now: int) -> Dict[str, Any]:
    """Create the escrows of allocation rows already written as 'pending'.

    `pending` maps the keystore name of a layer account to its rows. Each row carries the memo
    of its escrow in `_memo`. A layer pays only from its own share of the pool: rows it cannot
    fund are marked failed, and nothing is taken from another layer.

    The layers are separate accounts with their own sequence numbers, so they work at the same
    time (LAYERS_PARALLEL=0 puts them back one after the other). Each one holds its own lock
    and writes only its own rows; the summary is put together here, once all are done.
    """
    settings = get_settings()
    ks = KeyStore()
    issuer = ks.meta("issuer")
    vault_id = ks.meta("vault_id") or None
    jobs = [(account, rows, ks.wallet(account)) for account, rows in pending.items()]

    def work(job):
        account, rows, wallet = job
        try:
            return _fund_layer(account, rows, wallet, issuer, vault_id, settings.batch_mode, now)
        except Exception:
            # A layer that could not even read its position (node or database out of reach) must
            # not stop the others, nor the run. Its rows stay 'pending' and the keeper's
            # resolve_pending() settles each one from the ledger.
            log.exception("layer %s: escrow creation interrupted before it started", account)
            return {"created": 0, "failed": 0, "layer": {"escrows": 0, "unfunded": 0, "interrupted": len(rows)}}

    if settings.layers_parallel and len(jobs) > 1:
        with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="layer") as workers:
            futures = [workers.submit(work, job) for job in jobs]
        outcomes = [f.result() for f in futures]  # every layer has finished
    else:
        outcomes = [work(job) for job in jobs]
    for (account, _, _), outcome in zip(jobs, outcomes):
        summary["created"] += outcome["created"]
        summary["failed"] += outcome["failed"]
        summary["layers"][account] = outcome["layer"]
    return summary


def _fund_layer(account: str, rows: List[dict], layer_wallet: Any, issuer: str, vault_id: Optional[str],
                batch_mode: str, now: int) -> Dict[str, Any]:
    """One layer's escrows. Returns {'created', 'failed', 'layer'}: its counts and its line of the summary."""
    created = failed = 0
    with db.advisory_lock(f"layer:{layer_wallet.address}"):
        available = pool.position(layer_wallet.address, issuer, vault_id)
        budget = available.in_vault if vault_id else available.loose
        slots = xc.reserve_capacity(layer_wallet.address)  # each open escrow locks XRP reserve
        fundable, unfunded = [], []
        for row in rows:  # registry order; stop when the layer's pool share or reserve runs out
            if len(fundable) >= slots:
                row["_why"] = "insufficient_xrp_reserve"
                unfunded.append(row)
            elif row["amount"] <= budget:
                budget -= row["amount"]
                fundable.append(row)
            else:
                row["_why"] = "insufficient_pool"
                unfunded.append(row)
        specs = [esc.EscrowSpec(r["destination"], r["amount"], r["condition"], r["cancel_after"], r["_memo"],
                                window=int(r["cancel_after"]) - now)
                 for r in fundable]
        try:
            results = batch.fund_and_create(layer_wallet, issuer, specs, vault_id, batch_mode)
        except Exception:
            # Outcome unknown (timeout, node error). The rows stay 'pending' and the keeper's
            # resolve_pending() settles each one from the ledger; nothing is guessed here.
            log.exception("layer %s: escrow creation interrupted", account)
            with db.connect() as conn:
                for row in unfunded:
                    conn.execute("UPDATE allocations SET state = 'failed', failure_reason = %s, "
                                 "updated_at = now() WHERE id = %s", (row["_why"], row["id"]))
            return {"created": 0, "failed": len(unfunded),
                    "layer": {"escrows": 0, "unfunded": len(unfunded), "interrupted": len(fundable)}}
    with db.connect() as conn:
        for row, res in zip(fundable, results):
            if res["ok"]:
                conn.execute(
                    "UPDATE allocations SET state = 'open', escrow_sequence = %s, create_hash = %s, "
                    "cancel_after = %s, updated_at = now() WHERE id = %s",
                    (res["sequence"], res["batch_hash"] or res["hash"],
                     res.get("cancel_after") or row["cancel_after"], row["id"]),
                )
                conn.execute(
                    "INSERT INTO notifications (audience, kind, body, tx_hash) VALUES (%s, %s, %s, %s)",
                    (f"household:{row['household_id']}", "aid_waiting",
                     f"{row['amount']} RLUSD from {row['layer']} is waiting for you"
                     + (" (the difference with the aid you already hold from another disaster)"
                        if row.get("_overlap") else "") + row.get("_note", ""),
                     res["batch_hash"] or res["hash"]),
                )
                created += 1
            else:
                conn.execute(
                    "UPDATE allocations SET state = 'failed', failure_reason = 'ledger_refused', "
                    "updated_at = now() WHERE id = %s", (row["id"],))
                failed += 1
        for row in unfunded:
            conn.execute(
                "UPDATE allocations SET state = 'failed', failure_reason = %s, "
                "updated_at = now() WHERE id = %s", (row["_why"], row["id"]))
            failed += 1
    return {"created": created, "failed": failed,
            "layer": {"escrows": sum(1 for r in results if r["ok"]), "unfunded": len(unfunded)}}


def run_from_attestation(tx_hash: str) -> Dict[str, Any]:
    """The production entry point: disburse only on a validated committee attestation.

    A review (revision > 1) is acted on only if it follows, on the ledger, the attestation
    acted on last. What it pays is not taken from the review's own word: the engine compares
    its scores with the ones of the attestation before it and tops up only where a tier rose.
    A review that raises no tier moves the chain forward and no money.
    """
    from app.oracle import attest

    att = attest.read_attestation(tx_hash)
    settings = get_settings()
    if att["rules_hash"] != rules_engine.rules_hash(settings.rules_path):
        raise PermissionError("attestation was made under a different rules file")
    if att["revision"] == 1:
        return run(att["disaster_id"], att["hazard"], att["scores"], attestation_hash=tx_hash,
                   simulated=att["simulated"])
    nothing = {"disaster": att["disaster_id"], "households": 0, "created": 0, "failed": 0, "layers": {}}
    known = db.one("SELECT attestation_hash FROM disasters WHERE id = %s", (att["disaster_id"],))
    if known is None:
        raise PermissionError("review of a disaster that was never attested")
    if known["attestation_hash"] == tx_hash:
        return {**nothing, "already_run": True}
    if known["attestation_hash"] != att["previous"]:
        raise PermissionError("review does not follow the latest attestation of this disaster")
    rules = rules_engine.load_rules(settings.rules_path)
    before = attest.read_attestation(att["previous"])["scores"]
    raised = {zone for zone, score in att["scores"].items()
              if rules_engine.tier_for(score, rules)[0] > rules_engine.tier_for(before.get(zone, 0), rules)[0]}
    if any(score < before.get(zone, 0) for zone, score in att["scores"].items()) or set(before) - set(att["scores"]):
        raise PermissionError("review lowers or drops a score that was already attested")
    if not raised:
        with db.connect() as conn:
            conn.execute("UPDATE disasters SET attestation_hash = %s WHERE id = %s", (tx_hash, att["disaster_id"]))
        return {**nothing, "outcome": "no_change"}
    summary = run(att["disaster_id"], att["hazard"], att["scores"], attestation_hash=tx_hash,
                  simulated=att["simulated"], revision=att["revision"], pay_zones=raised)
    return {**summary, "outcome": "top_up", "raised": sorted(raised)}

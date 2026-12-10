"""Ground reports as the operator's system handles them: receive, score, review.

field.py says what a report is and what it is worth; this module keeps them (table
field_reports) and feeds them to the review cycle (cycle.py) as the reports source.

  receive  the agent's signed report is checked and stored, with its text and signature
  score    the scorer's answer is stored next to it, whole
  review   the instruments publish the highest they measured (read again from the provider for a
           real disaster), the reports source publishes the mean per zone of the reports
           counted, and the three agents decide as for any review

In this prototype the server holds the field agents' keys, as it holds every other key: the
agent picks its name on the page and the server signs. A real agent signs on its own phone
and sends the signed message; `receive` then does only the checking.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from app import db, xrpl_client as xc
from app.config import get_settings
from app.oracle import attest, cycle, field, review, sources
from app.oracle.agents import Message
from app.rules import engine as rules_engine
from app.secrets_store import KeyStore
from xrpl.wallet import Wallet

log = logging.getLogger("relief.intake")


def _rules() -> Mapping[str, Any]:
    return rules_engine.load_rules(get_settings().rules_path)


def ensure_keys(ks: KeyStore, rules: Mapping[str, Any]) -> List[str]:
    """Give every field agent in the rules a key. They sign messages, never transactions, so
    they need no account on the ledger. Returns the names that were created."""
    made = []
    for agent in field.config(rules)[0]:
        if not ks.has(agent.account):
            ks.put(agent.account, Wallet.create())
            made.append(agent.name)
    return made


def ready() -> str:
    """Why ground reports cannot be taken yet, or ''."""
    try:
        db.one("SELECT 1 AS ok FROM field_reports LIMIT 1")
    except Exception:
        return "the field_reports table is missing: run  python scripts/upgrade_db.py"
    ks = KeyStore()
    if any(not ks.has(a.account) for a in field.config(_rules())[0]):
        return "the field agents have no keys yet: run  python scripts/upgrade_db.py"
    return ""


def zones_of(disaster_id: str) -> List[str]:
    """The zones a report can be about: those the instruments measured for this disaster."""
    history = cycle.blocks(disaster_id)
    if not history:
        return []
    first = history[0]["informs"]
    return sorted({z for role in ("primary", "confirm") for z in first.get(role, {})})


def receive(disaster_id: str, zone: str, agent_name: str, text: str) -> int:
    """Sign (demo: with the key the server holds for this agent), check and store one report.
    Returns its id. Raises ValueError with the reason when the report is refused."""
    rules = _rules()
    agents, _, max_chars = field.config(rules)
    agent = next((a for a in agents if a.name == agent_name), None)
    if agent is None:
        raise ValueError(f"{agent_name} is not an accredited field agent")
    text = field.clean(text)
    problem = field.text_problem(text, max_chars)
    if problem:
        raise ValueError(problem)
    disaster = db.one("SELECT attestation_hash FROM disasters WHERE id = %s", (disaster_id,))
    if disaster is None or not disaster["attestation_hash"]:
        raise ValueError("no attested disaster with this id")
    if zone not in zones_of(disaster_id):
        raise ValueError("this zone is not part of this disaster")
    ks = KeyStore()
    now = int(time.time())
    message = field.signed_report(disaster_id, zone, text, agent, ks.wallet(agent.account), now)
    problem = field.report_problem(message, text, {a.name: ks.address(a.account) for a in agents}, now)
    if problem:
        raise ValueError(problem)
    row = db.one(
        "INSERT INTO field_reports (disaster_id, zone_code, reporter, body, body_hash, sent_at, public_key, signature) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
        (disaster_id, zone, agent.name, text, message.content["body_hash"], now, message.public_key,
         message.signature))
    if row is None:
        raise ValueError("this report was already received")
    return int(row["id"])


def score(report_id: int, using: Optional[field.Scorer] = None) -> field.Assessment:
    """Have the scorer read one stored report and keep its answer."""
    rules = _rules()
    row = db.one("SELECT r.*, d.hazard, z.name AS zone_name FROM field_reports r JOIN disasters d ON d.id = r.disaster_id "
                 "JOIN zones z ON z.zone_code = r.zone_code WHERE r.id = %s", (report_id,))
    if row is None:
        raise LookupError("no such report")
    try:
        result = field.assess(row["hazard"], f"{row['zone_name']} ({row['zone_code']})", row["body"], rules, using)
    except Exception as exc:
        db.execute("UPDATE field_reports SET state = 'failed', answer = %s WHERE id = %s",
                   (json.dumps({"error": type(exc).__name__}), report_id))
        raise
    db.execute("UPDATE field_reports SET state = %s, score = %s, scorer = %s, answer = %s WHERE id = %s",
               ("scored" if result.usable else "unusable", result.score if result.usable else None,
                result.scorer, json.dumps(result.to_dict()), report_id))
    return result


def verified(row: Mapping[str, Any], addresses: Mapping[str, str]) -> bool:
    """A stored report still carries its agent's signature over this exact text."""
    message = Message(row["disaster_id"], "INFORM", row["reporter"], {
        "kind": field.KIND, "zone": row["zone_code"], "body_hash": row["body_hash"],
        "sent_at": int(row["sent_at"])}, row["public_key"], row["signature"])
    return not field.report_problem(message, row["body"], addresses)


def reports(disaster_id: str) -> List[Dict[str, Any]]:
    """Every report received for a disaster, newest first, each with what became of it."""
    rows = db.query("SELECT r.*, z.name AS zone_name FROM field_reports r JOIN zones z ON z.zone_code = r.zone_code "
                    "WHERE r.disaster_id = %s ORDER BY r.id DESC", (disaster_id,))
    aside = _set_aside_blocks(disaster_id)
    for r in rows:
        r["reason"] = (r["answer"] or {}).get("reason", "")
        r["set_aside"] = r["review_block"] in aside
    return rows


def _set_aside_blocks(disaster_id: str) -> set:
    return {b["block"] for b in cycle.blocks(disaster_id)
            if b["decision"] and b["decision"].get("outcome") == review.SET_ASIDE}


def usable(disaster_id: str) -> List[Dict[str, Any]]:
    """The reports a review may count: scored, still correctly signed by an accredited agent,
    and not part of a review the council set aside."""
    ks = KeyStore()
    addresses = {a.name: ks.address(a.account) for a in field.config(_rules())[0] if ks.has(a.account)}
    aside = _set_aside_blocks(disaster_id)
    rows = db.query("SELECT * FROM field_reports WHERE disaster_id = %s AND state = 'scored' ORDER BY id",
                    (disaster_id,))
    return [r for r in rows if r["review_block"] not in aside and verified(r, addresses)]


def waiting(disaster_id: str) -> int:
    """How many scored reports no review has looked at yet."""
    return int(db.one("SELECT count(*) AS n FROM field_reports WHERE disaster_id = %s AND state = 'scored' "
                      "AND review_block IS NULL", (disaster_id,))["n"])


def peak(history: List[Mapping[str, Any]], fresh: Mapping[str, Mapping[str, float]]) -> Dict[str, Dict[str, float]]:
    """Pure. The highest sub-score each instrument role published for each zone, over every round
    on record and the reading just made. A storm that has passed still happened: a review weighs
    the ground reports against the worst the instruments measured, not against today's calm."""
    out: Dict[str, Dict[str, float]] = {}
    for informs in [b["informs"] for b in history] + [fresh]:
        for role in ("primary", "confirm"):
            for zone, value in informs.get(role, {}).items():
                kept = out.setdefault(role, {})
                kept[zone] = max(kept.get(zone, 0.0), float(value))
    return out


def instruments(disaster_id: str) -> Tuple[Dict[str, Dict[str, float]], Dict[str, Dict[str, Any]]]:
    """What the instrument roles publish at a review, and its basis. A simulated disaster
    republishes its first readings. A real one is read again from the provider, and each role
    publishes the highest it has measured since the first attestation."""
    history = cycle.blocks(disaster_id)
    first = history[0]["informs"]
    disaster = db.one("SELECT hazard, simulated FROM disasters WHERE id = %s", (disaster_id,))
    if disaster["simulated"]:
        return {role: dict(values) for role, values in first.items() if role in ("primary", "confirm")}, {}
    fresh: Dict[str, Dict[str, float]] = {}
    basis: Dict[str, Dict[str, Any]] = {}
    try:
        fresh, basis = sources.instrument_evidence(disaster["hazard"], zones_of(disaster_id), _rules())
    except sources.SourceNotReady as exc:  # the review still runs, on the readings already on record
        log.warning("instruments not read again for %s: %s", disaster_id, exc)
    out = peak(history, fresh)
    for role in out:
        basis.setdefault(role, {"provider": sources.PROVIDER, "note": "not read again at this review"})
        basis[role]["published"] = "highest measured since the first attestation"
    return out, basis


def readings(disaster_id: str) -> Tuple[Dict[str, Dict[str, float]], Dict[str, Dict[str, Any]], List[int]]:
    """The readings for a review made from ground reports: the instrument roles publish what
    `instruments` gives, the reports source publishes field.zone_subscores.
    Returns (readings, basis, ids of the reports this review looks at)."""
    _, needed, _ = field.config(_rules())
    out, basis = instruments(disaster_id)
    rows = usable(disaster_id)
    subscores = field.zone_subscores(rows, needed)
    if subscores:
        out["reports"] = subscores
    # Marked as looked at: every report of a zone that made the reading, also an agent's older
    # ones that its latest replaced. Reports of a zone still short of agents keep waiting.
    return out, {**basis, "reports": field.digest(rows, needed)}, [int(r["id"]) for r in rows if r["zone_code"] in subscores]


def due(disaster_id: str) -> Tuple[int, str]:
    """(seconds until the fixed rhythm allows the next review, why none can take place at all)."""
    rules = _rules()
    disaster = db.one("SELECT attestation_hash FROM disasters WHERE id = %s", (disaster_id,))
    latest = attest.read_attestation(disaster["attestation_hash"])
    earlier = attest._follows(disaster_id, latest["revision"] + 1, disaster["attestation_hash"])
    if earlier is None:
        return 0, "the latest attestation of this disaster cannot be read on the ledger"
    now = xc.ledger_time()
    wait = review.wait_seconds(int(earlier["date"]), now, rules)
    problem = review.timing_problem(latest["revision"] + 1, int(earlier["date"]), int(earlier["started"]),
                                    now + wait, rules)
    return wait, problem


def run_review(disaster_id: str) -> Dict[str, Any]:
    """One review of the disaster with every ground report that counts. The reports counted for
    the first time are marked with the review they entered in."""
    made, basis, ids = readings(disaster_id)
    if "reports" not in made:
        return {"attested": False, "decision": "refused", "reason": "no zone has enough usable ground reports yet"}
    out = cycle.run_review(disaster_id, made, basis=basis)
    if out.get("block") and (out.get("attested") or out.get("decision") == review.HOLD):
        db.execute("UPDATE field_reports SET review_block = %s WHERE id = ANY(%s) AND review_block IS NULL",
                   (int(out["block"]), ids))
    return out

"""The record check at work: check a household's record, keep the transcript, put its hash on the ledger.

What is kept where:
  database  the paragraph, the recorded conditions, the whole check (it quotes the paragraph)
  ledger    codes and hashes only. In the memo of every escrow paid to the household: the need
            score it was computed with ("n"), the condition codes that score is made of ("nc")
            and the hash of the latest check of that record ("na"). And one anchoring
            transaction from the programme account when checks have run.
The score itself is never stored: it is recomputed from the record and the rules each time
(rules.engine.need_breakdown), so there is no number for anybody to edit.
"""
from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from app import db
from app.config import get_settings
from app.needs import check
from app.oracle.council import transcript_hash
from app.rules import engine as rules_engine

log = logging.getLogger(__name__)
ANCHOR_ACCOUNT = "Programme"
ANCHOR_KIND = "needs"


def case_for(household: Mapping[str, Any], rules: Mapping[str, Any]) -> check.Case:
    # The label is the start of the salted hash: enough to tell cases apart, and not an identity.
    return check.build_case(str(household["household_hash"])[:12], household.get("situation") or "",
                            household.get("conditions") or [], rules)


def examine(household: Mapping[str, Any], rules: Mapping[str, Any],
            voice: Optional[check.Voice] = None) -> check.Check:
    """The check alone: nothing is stored, nothing is sent to the ledger."""
    from app.needs import check_llm  # local import: the model voice is optional

    specialists, challenger = check.config(rules)
    return check.run(case_for(household, rules), specialists, challenger, voice or check_llm.voice())


def leaves_digest(leaves: Iterable[Sequence[Any]]) -> str:
    """One hash for a set of checks: [household hash, transcript hash, case digest] each."""
    rows = sorted([str(h), str(t), str(c)] for h, t, c in leaves)
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def problems(row: Mapping[str, Any]) -> List[str]:
    """Check a stored check against itself: is the transcript the one that was hashed, are its
    quotes in the paragraph, do the findings follow from it? Empty list: the record holds together."""
    out: List[str] = []
    transcript = row["transcript"]
    if transcript_hash(transcript) != row["transcript_hash"]:
        out.append("the check on file is not the one that was hashed")
    result = transcript[-1]["content"] if transcript else {}
    if result.get("kind") != "result":
        return out + ["the check has no result"]
    if result["findings"] != row["findings"] or bool(result["consistent"]) != bool(row["consistent"]):
        out.append("the findings on file are not the ones of the check")
    situation = next((m["content"]["text"] for m in transcript if m["content"].get("kind") == "brief"), "")
    for m in transcript:
        quote = m["content"].get("quote")
        if quote and not check.quoted(quote, situation):
            out.append(f"{m['sender']} quotes words that are not in the paragraph")
    return out


def store(household: Mapping[str, Any], result: check.Check, rules_hash: str) -> int:
    with db.connect() as conn:
        row = conn.execute(
            "INSERT INTO need_checks (household_id, case_digest, consistent, findings, voice, transcript, "
            "transcript_hash, rules_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (household["id"], result.case.digest(), result.consistent, json.dumps(result.findings), result.voice,
             json.dumps([m.to_dict() for m in result.messages]), result.transcript_hash(), rules_hash)).fetchone()
        conn.execute("UPDATE households SET need_check = %s WHERE id = %s", (row["id"], household["id"]))
        return int(row["id"])


def anchor(check_ids: Sequence[int]) -> Optional[str]:
    """One transaction that carries the hash of these checks. Returns its hash."""
    from xrpl.models.transactions import AccountSet

    from app import xrpl_client as xc
    from app.secrets_store import KeyStore

    if not check_ids:
        return None
    rows = db.query("SELECT a.id, a.transcript_hash, a.case_digest, a.rules_hash, a.consistent, h.household_hash "
                    "FROM need_checks a JOIN households h ON h.id = a.household_id WHERE a.id = ANY(%s)",
                    (list(check_ids),))
    memo: Dict[str, Any] = {
        "k": ANCHOR_KIND, "count": len(rows), "flagged": sum(1 for r in rows if not r["consistent"]),
        "rules": rows[0]["rules_hash"],
        "dg": leaves_digest((r["household_hash"], r["transcript_hash"], r["case_digest"]) for r in rows)}
    if len(rows) == 1:  # one household: its own line, so the transaction can be read without a list
        memo.update({"h": rows[0]["household_hash"], "na": rows[0]["transcript_hash"]})
    wallet = KeyStore().wallet(ANCHOR_ACCOUNT)
    tx_hash = xc.submit(AccountSet(account=wallet.address, memos=[xc.memo(memo)]), wallet)["hash"]
    db.execute("UPDATE need_checks SET anchor_hash = %s WHERE id = ANY(%s)", (tx_hash, list(check_ids)))
    return tx_hash


def stale(household: Mapping[str, Any], rules: Mapping[str, Any]) -> bool:
    """No check yet, or one that was about another paragraph, another record or another list."""
    if household.get("need_check") is None:
        return True
    known = db.one("SELECT case_digest FROM need_checks WHERE id = %s", (household["need_check"],))
    return known is None or known["case_digest"] != case_for(household, rules).digest()


def run(household_ids: Optional[Sequence[int]] = None, only_stale: bool = False,
        voice: Optional[check.Voice] = None, on_ledger: bool = True, workers: int = 6) -> Dict[str, Any]:
    """Check the record of these households (all of them by default) and anchor the result.

    The checks run side by side (a model voice takes seconds per agent); each is stored when it
    ends, and one transaction anchors the lot. If the ledger cannot be reached the checks are
    kept and `anchor` is None: the escrow memos still carry each hash."""
    settings = get_settings()
    rules = rules_engine.load_rules(settings.rules_path)
    rules_hash = rules_engine.rules_hash(settings.rules_path)
    households = db.query("SELECT * FROM households" + (" WHERE id = ANY(%s)" if household_ids else "")
                          + " ORDER BY id", (list(household_ids),) if household_ids else ())
    todo = [h for h in households if not only_stale or stale(h, rules)]

    def one(h: Mapping[str, Any]) -> check.Check:
        result = examine(h, rules, voice)
        result.id = store(h, result, rules_hash)
        return result

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        done = list(pool.map(one, todo))
    ids = [r.id for r in done]
    tx_hash = None
    if ids and on_ledger:
        try:
            tx_hash = anchor(ids)
        except Exception:
            log.exception("the checks were stored but not anchored")
    return {"checked": len(ids), "skipped": len(households) - len(todo), "anchor": tx_hash, "ids": ids,
            "flagged": sum(1 for r in done if not r.consistent)}


def latest(household_id: int) -> Optional[Dict[str, Any]]:
    """The latest check of a household's record, ready to show, and whether it holds together."""
    row = db.one("SELECT a.* FROM need_checks a JOIN households h ON h.need_check = a.id WHERE h.id = %s",
                 (household_id,))
    if row is None:
        return None
    row["result"] = row["transcript"][-1]["content"]
    row["flags"] = [f for f in row["findings"] if f["status"] != check.SUPPORTED]
    row["problems"] = problems(row)
    return row

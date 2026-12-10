"""The need committee at work: discuss a household, keep the record, put its hash on the ledger.

What is kept where:
  database  the paragraph, the whole discussion (it quotes the paragraph), the score
  ledger    hashes only. One anchoring transaction from the programme account when the committee
            has sat, and then, in the memo of every escrow paid to the household, the score it
            was computed with ("n") and the hash of the discussion that set it ("na").
So anyone who is shown a discussion can check that it is the one the payment refers to, and
that it existed before the disaster; nobody learns anything about the household from the ledger.
"""
from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from app import db
from app.config import get_settings
from app.needs import committee
from app.oracle.council import transcript_hash
from app.rules import engine as rules_engine

log = logging.getLogger(__name__)
ANCHOR_ACCOUNT = "Programme"
ANCHOR_KIND = "needs"


def case_for(household: Mapping[str, Any], rules: Mapping[str, Any]) -> committee.Case:
    # The label is the start of the salted hash: enough to tell cases apart, and not an identity.
    return committee.build_case(str(household["household_hash"])[:12], household["zone_code"],
                                household["members"], household["prior_disasters"],
                                household.get("situation") or "", rules)


def discuss(household: Mapping[str, Any], rules: Mapping[str, Any],
            voice: Optional[committee.Voice] = None) -> committee.Assessment:
    """The discussion alone: nothing is stored, nothing is sent to the ledger."""
    from app.needs import committee_llm  # local import: the model voice is optional

    specialists, challenger = committee.config(rules)
    settle = float(rules["needs"].get("settle_within", 2))
    return committee.run(case_for(household, rules), specialists, challenger,
                         voice or committee_llm.voice(settle), committee.ScriptedVoice(settle))


def leaves_digest(leaves: Iterable[Sequence[Any]]) -> str:
    """One hash for a set of assessments: [household hash, score, transcript hash, case digest] each."""
    rows = sorted([str(h), f"{float(s):.1f}", str(t), str(c)] for h, s, t, c in leaves)
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def problems(row: Mapping[str, Any]) -> List[str]:
    """Check a stored assessment against itself: is the record the one that was hashed, does the
    score follow from it, did it stay in the band? Empty list: the record holds together."""
    out: List[str] = []
    transcript = row["transcript"]
    if transcript_hash(transcript) != row["transcript_hash"]:
        out.append("the discussion on file is not the one that was hashed")
    decision = transcript[-1]["content"] if transcript else {}
    if decision.get("kind") != "decision":
        return out + ["the discussion has no decision"]
    settled = sum(float(a["settled"]) for a in decision["adjustments"].values())
    expected = min(max(float(decision["baseline"]) + settled, float(decision["low"])), float(decision["high"]))
    if abs(expected - float(row["score"])) > 0.05 or abs(float(decision["score"]) - float(row["score"])) > 0.05:
        out.append("the score is not the baseline plus the settled adjustments, held in the band")
    if not float(row["low"]) <= float(row["score"]) <= float(row["high"]):
        out.append("the score is outside the band")
    situation = next((m["content"]["text"] for m in transcript if m["content"].get("kind") == "brief"), "")
    for m in transcript:
        for quote in m["content"].get("quotes", []):
            if not committee.quoted(quote, situation):
                out.append(f"{m['sender']} quotes words that are not in the paragraph")
    return out


def store(household: Mapping[str, Any], assessment: committee.Assessment, rules_hash: str) -> int:
    case = assessment.case
    with db.connect() as conn:
        row = conn.execute(
            "INSERT INTO need_assessments (household_id, case_digest, baseline, low, high, score, voice, "
            "transcript, transcript_hash, rules_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (household["id"], case.digest(), case.baseline, case.low, case.high, assessment.score,
             assessment.voice, json.dumps([m.to_dict() for m in assessment.messages]),
             assessment.transcript_hash(), rules_hash)).fetchone()
        conn.execute("UPDATE households SET need_score = %s, need_assessment = %s WHERE id = %s",
                     (assessment.score, row["id"], household["id"]))
        return int(row["id"])


def anchor(assessment_ids: Sequence[int]) -> Optional[str]:
    """One transaction that carries the hash of these assessments. Returns its hash."""
    from xrpl.models.transactions import AccountSet

    from app import xrpl_client as xc
    from app.secrets_store import KeyStore

    if not assessment_ids:
        return None
    rows = db.query("SELECT a.id, a.score, a.transcript_hash, a.case_digest, a.rules_hash, h.household_hash "
                    "FROM need_assessments a JOIN households h ON h.id = a.household_id WHERE a.id = ANY(%s)",
                    (list(assessment_ids),))
    memo: Dict[str, Any] = {
        "k": ANCHOR_KIND, "count": len(rows), "rules": rows[0]["rules_hash"],
        "dg": leaves_digest((r["household_hash"], r["score"], r["transcript_hash"], r["case_digest"]) for r in rows)}
    if len(rows) == 1:  # one household: its own line, so the transaction can be read without a list
        memo.update({"h": rows[0]["household_hash"], "n": float(rows[0]["score"]), "na": rows[0]["transcript_hash"]})
    wallet = KeyStore().wallet(ANCHOR_ACCOUNT)
    tx_hash = xc.submit(AccountSet(account=wallet.address, memos=[xc.memo(memo)]), wallet)["hash"]
    db.execute("UPDATE need_assessments SET anchor_hash = %s WHERE id = ANY(%s)", (tx_hash, list(assessment_ids)))
    return tx_hash


def stale(household: Mapping[str, Any], rules: Mapping[str, Any]) -> bool:
    """No discussion yet, or one that was about another paragraph, other variables or another band."""
    if household.get("need_assessment") is None:
        return True
    known = db.one("SELECT case_digest FROM need_assessments WHERE id = %s", (household["need_assessment"],))
    return known is None or known["case_digest"] != case_for(household, rules).digest()


def run(household_ids: Optional[Sequence[int]] = None, only_stale: bool = False,
        voice: Optional[committee.Voice] = None, on_ledger: bool = True, workers: int = 6) -> Dict[str, Any]:
    """Sit the committee for these households (all of them by default) and anchor the result.

    The discussions run side by side (a model voice takes seconds per agent); each is stored
    when it ends, and one transaction anchors the lot. If the ledger cannot be reached the
    discussions are kept and `anchor` is None: the escrow memos still carry each hash."""
    settings = get_settings()
    rules = rules_engine.load_rules(settings.rules_path)
    rules_hash = rules_engine.rules_hash(settings.rules_path)
    households = db.query("SELECT * FROM households" + (" WHERE id = ANY(%s)" if household_ids else "")
                          + " ORDER BY id", (list(household_ids),) if household_ids else ())
    todo = [h for h in households if not only_stale or stale(h, rules)]

    def one(h: Mapping[str, Any]) -> int:
        return store(h, discuss(h, rules, voice), rules_hash)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        ids = list(pool.map(one, todo))
    tx_hash = None
    if ids and on_ledger:
        try:
            tx_hash = anchor(ids)
        except Exception:
            log.exception("the need assessments were stored but not anchored")
    return {"assessed": len(ids), "skipped": len(households) - len(todo), "anchor": tx_hash, "ids": ids}


def latest(household_id: int) -> Optional[Dict[str, Any]]:
    """The assessment in force for a household, ready to show: its record, and whether it holds together."""
    row = db.one("SELECT a.* FROM need_assessments a JOIN households h ON h.need_assessment = a.id "
                 "WHERE h.id = %s", (household_id,))
    if row is None:
        return None
    row["decision"] = row["transcript"][-1]["content"]
    row["problems"] = problems(row)
    return row

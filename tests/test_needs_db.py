"""The need record through the database: a check is stored, flags a wrong record, goes stale
when the record changes, and never touches the score. Needs Postgres with the need_checks table; no ledger."""
import uuid

import pytest

from app import db, registry
from app.config import get_settings
from app.needs import assess, check
from app.rules import engine as rules_engine


def _ready() -> bool:
    try:
        db.one("SELECT 1 AS ok FROM need_checks LIMIT 1")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _ready(), reason="needs Postgres with the need_checks table")


@pytest.fixture()
def household():
    """A household of its own, removed afterwards with its checks."""
    tag = uuid.uuid4().hex
    row = db.one(
        "INSERT INTO households (household_hash, national_id_hash, zone_code, address, members, situation, "
        "conditions) VALUES (%s, %s, 'JP-27-104', %s, 1, %s, %s) RETURNING *",
        (f"test-{tag}", f"nid-{tag}", f"test {tag}", registry.SITUATIONS[7], registry.CONDITIONS[7]))
    yield row
    db.execute("DELETE FROM households WHERE id = %s", (row["id"],))


def test_a_check_is_stored_flags_a_wrong_record_and_leaves_the_score_alone(household):
    rules = rules_engine.load_rules(get_settings().rules_path)
    score = rules_engine.need_breakdown(1, 0, household["conditions"], rules)[0]
    assert score == 47 and assess.stale(household, rules)
    out = assess.run([household["id"]], voice=check.ScriptedVoice(), on_ledger=False)
    assert out["checked"] == 1 and out["flagged"] == 0 and out["anchor"] is None
    h = db.one("SELECT * FROM households WHERE id = %s", (household["id"],))
    record = assess.latest(household["id"])
    assert record["problems"] == [] and record["consistent"] and record["voice"] == "scripted"
    assert h["need_check"] == record["id"] and len(record["transcript_hash"]) == 64
    assert not assess.stale(h, rules)
    assert assess.run([household["id"]], only_stale=True, on_ledger=False)["checked"] == 0
    # Somebody adds a condition the paragraph does not show: the check goes stale, runs again and flags it.
    db.execute("UPDATE households SET conditions = conditions || %s WHERE id = %s", (["wheelchair"], household["id"]))
    again = assess.run([household["id"]], only_stale=True, voice=check.ScriptedVoice(), on_ledger=False)
    assert again["checked"] == 1 and again["flagged"] == 1
    flags = assess.latest(household["id"])["flags"]
    assert [(f["code"], f["status"]) for f in flags] == [("wheelchair", "unsupported")]
    # The flag is a note. The score is still the arithmetic of the record, flagged or not.
    h = db.one("SELECT * FROM households WHERE id = %s", (household["id"],))
    assert rules_engine.need_breakdown(1, 0, h["conditions"], rules)[0] == score + 6
    assert db.one("SELECT count(*) AS n FROM need_checks WHERE household_id = %s", (household["id"],))["n"] == 2

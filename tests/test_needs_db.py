"""The need committee through the database: a discussion is stored, sets the household's score,
and goes stale when the paragraph changes. Needs Postgres with the need_assessments table; no ledger."""
import uuid

import pytest

from app import db, registry
from app.config import get_settings
from app.needs import assess, committee
from app.rules import engine as rules_engine


def _ready() -> bool:
    try:
        db.one("SELECT 1 AS ok FROM need_assessments LIMIT 1")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _ready(), reason="needs Postgres with the need_assessments table")


@pytest.fixture()
def household():
    """A household of its own, removed afterwards with its discussions."""
    tag = uuid.uuid4().hex
    row = db.one(
        "INSERT INTO households (household_hash, national_id_hash, zone_code, address, members, situation) "
        "VALUES (%s, %s, 'JP-27-104', %s, 1, %s) RETURNING *",
        (f"test-{tag}", f"nid-{tag}", f"test {tag}", registry.SITUATIONS[7]))
    yield row
    db.execute("DELETE FROM households WHERE id = %s", (row["id"],))


def test_a_discussion_is_stored_and_sets_the_score_the_engine_pays_on(household):
    rules = rules_engine.load_rules(get_settings().rules_path)
    assert assess.stale(household, rules)
    out = assess.run([household["id"]], voice=committee.ScriptedVoice(), on_ledger=False)
    assert out["assessed"] == 1 and out["anchor"] is None
    h = db.one("SELECT * FROM households WHERE id = %s", (household["id"],))
    record = assess.latest(household["id"])
    assert record["problems"] == [] and record["voice"] == "scripted" and len(record["transcript_hash"]) == 64
    assert float(h["need_score"]) == float(record["score"]) == 58 and h["need_assessment"] == record["id"]
    assert float(record["low"]) <= float(record["score"]) <= float(record["high"])
    assert not assess.stale(h, rules)
    # Nothing to do the second time; and the committee sits again once the paragraph has changed.
    assert assess.run([household["id"]], only_stale=True, on_ledger=False)["assessed"] == 0
    db.execute("UPDATE households SET situation = %s WHERE id = %s", (registry.SITUATIONS[13], household["id"]))
    again = assess.run([household["id"]], only_stale=True, voice=committee.ScriptedVoice(), on_ledger=False)
    assert again["assessed"] == 1 and float(assess.latest(household["id"])["score"]) < 45
    assert db.one("SELECT count(*) AS n FROM need_assessments WHERE household_id = %s",
                  (household["id"],))["n"] == 2  # earlier discussions are kept


def test_the_database_refuses_a_score_outside_its_band(household):
    with pytest.raises(Exception):
        db.execute(
            "INSERT INTO need_assessments (household_id, case_digest, baseline, low, high, score, voice, "
            "transcript, transcript_hash, rules_hash) VALUES (%s, 'x', 45, 25, 65, 90, 'scripted', '[]', 'x', 'x')",
            (household["id"],))

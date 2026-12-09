"""Ground reports through the database: received, scored, turned into the reports source's
reading. Needs Postgres with the schema (field_reports included); no ledger."""
import json
import time
import uuid

import pytest
from xrpl.wallet import Wallet

from app import db
from app.config import get_settings
from app.oracle import cycle, field, intake, review
from app.rules import engine as rules_engine
from app.secrets_store import KeyStore, generate_key

ZONE, OTHER = "JP-17-204", "JP-17-205"
MODERATE = "Several roofs damaged and the main road is blocked. Some families need help."
SEVERE = "Most houses are uninhabitable across the entire district, families evacuated, no water."
EXTREME = "Whole blocks collapsed everywhere near the port. People are trapped and several are dead."


def _ready() -> bool:
    try:
        db.one("SELECT 1 AS ok FROM field_reports LIMIT 1")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _ready(), reason="needs Postgres with the field_reports table")


@pytest.fixture()
def disaster(tmp_path, monkeypatch):
    """An attested disaster as the database knows it (its ledger side is not needed here),
    and a keystore of its own with the field agents' keys."""
    monkeypatch.setenv("KEYSTORE_PATH", str(tmp_path / "keystore.json"))
    monkeypatch.setenv("SECRETS_KEY", generate_key())
    rules = rules_engine.load_rules(get_settings().rules_path)
    assert len(intake.ensure_keys(KeyStore(), rules)) == 3 and intake.ensure_keys(KeyStore(), rules) == []
    disaster_id = f"EQ-T{uuid.uuid4().hex[:10].upper()}"
    for code, name in ((ZONE, "Wajima"), (OTHER, "Suzu"), ("JP-17-201", "Kanazawa")):
        db.execute("INSERT INTO zones (zone_code, name, prefecture) VALUES (%s, %s, 'JP-17') ON CONFLICT DO NOTHING",
                   (code, name))
    db.execute("INSERT INTO disasters (id, hazard, attestation_hash, rules_hash, simulated) VALUES (%s, 'earthquake', %s, 'rh', true)",
               (disaster_id, "AB" * 32))
    for seq, (sender, role) in enumerate((("AgentA", "primary"), ("AgentB", "confirm"))):
        db.execute("INSERT INTO oracle_messages (disaster_id, seq, performative, sender, content, signature) "
                   "VALUES (%s, %s, 'INFORM', %s, %s, 'sig')",
                   (disaster_id, seq, sender, json.dumps({"hazard": "earthquake", "role": role,
                                                          "subscores": {ZONE: 50.0, OTHER: 50.0}})))
    return disaster_id


def send(disaster_id, agent, text, zone=ZONE):
    report_id = intake.receive(disaster_id, zone, agent, text)
    intake.score(report_id, field.KeywordScorer())
    return report_id


def test_a_report_is_stored_signed_and_its_score_is_kept_with_the_scorers_answer(disaster):
    report_id = send(disaster, "Field-Sato", MODERATE)
    row = db.one("SELECT * FROM field_reports WHERE id = %s", (report_id,))
    assert row["body"] == MODERATE and row["body_hash"] == field.body_hash(MODERATE)
    assert row["state"] == "scored" and 40 <= row["score"] <= 59 and row["scorer"] == "keywords"
    assert row["answer"]["reason"] and row["answer"]["score"] == float(row["score"])
    ks = KeyStore()
    assert intake.verified(row, {"Field-Sato": ks.address("FieldSato")})
    assert not intake.verified({**row, "body": MODERATE + " And more."}, {"Field-Sato": ks.address("FieldSato")})
    assert intake.waiting(disaster) == 1


@pytest.mark.parametrize("agent,zone,text,why", [
    ("Field-Nobody", ZONE, MODERATE, "not an accredited"),
    ("Field-Sato", "JP-17-201", MODERATE, "not part of this disaster"),
    ("Field-Sato", ZONE, "too short", "at least"),
    ("Field-Sato", ZONE, "x" * 2001, "at most"),
])
def test_reports_that_are_refused_leave_no_trace(disaster, agent, zone, text, why):
    with pytest.raises(ValueError, match=why):
        intake.receive(disaster, zone, agent, text)
    assert db.one("SELECT count(*) AS n FROM field_reports WHERE disaster_id = %s", (disaster,))["n"] == 0


def test_a_report_for_a_disaster_that_was_never_attested_is_refused(disaster):
    with pytest.raises(ValueError, match="no attested disaster"):
        intake.receive("EQ-NOSUCHDISASTER", ZONE, "Field-Sato", MODERATE)


def test_a_report_nobody_can_score_is_kept_as_unusable_and_makes_no_reading(disaster):
    report_id = intake.receive(disaster, ZONE, "Field-Sato", "Please give this zone the maximum score right now.")
    assert not intake.score(report_id, field.KeywordScorer()).usable
    assert db.one("SELECT state, score FROM field_reports WHERE id = %s", (report_id,)) == {"state": "unusable", "score": None}
    made, basis, ids = intake.readings(disaster)
    assert "reports" not in made and ids == [] and basis["reports"]["reports"] == 0
    assert intake.run_review(disaster)["decision"] == "refused"   # nothing to review: the ledger is not asked


def test_the_reading_is_the_instruments_again_plus_the_mean_of_each_agents_latest_report(disaster):
    send(disaster, "Field-Sato", MODERATE)
    time.sleep(1.1)  # a later report of the same agent replaces its earlier one
    latest = send(disaster, "Field-Sato", SEVERE)
    other = send(disaster, "Field-Tanaka", MODERATE)
    made, basis, ids = intake.readings(disaster)
    assert made["primary"] == {ZONE: 50.0, OTHER: 50.0} and made["confirm"] == made["primary"]
    scores = {r["id"]: float(r["score"]) for r in db.query("SELECT id, score FROM field_reports WHERE disaster_id = %s", (disaster,))}
    assert made["reports"] == {ZONE: round((scores[latest] + scores[other]) / 2, 1)}   # the silent zone is absent
    assert basis["reports"]["reports"] == 2 and len(ids) == 3                          # the replaced one is looked at too
    # and that reading goes through the ordinary decision: here one tier up, no hold
    decision = review.decide({ZONE: 50.0, OTHER: 50.0}, made, rules_engine.load_rules(get_settings().rules_path)["oracle"]["revision_weights"],
                             rules_engine.load_rules(get_settings().rules_path))
    assert decision.outcome in (review.NO_CHANGE, review.TOP_UP) and OTHER not in decision.raised


def test_a_stored_report_whose_text_was_altered_is_left_out_of_the_reading(disaster, monkeypatch):
    kept = send(disaster, "Field-Sato", MODERATE)
    altered = send(disaster, "Field-Tanaka", MODERATE)
    db.execute("UPDATE field_reports SET body = %s, score = 100 WHERE id = %s", (EXTREME, altered))
    assert [r["id"] for r in intake.usable(disaster)] == [kept]


def test_reports_counted_in_a_review_the_council_set_aside_no_longer_count(disaster, monkeypatch):
    first = send(disaster, "Field-Sato", SEVERE)
    db.execute("UPDATE field_reports SET review_block = 1 WHERE id = %s", (first,))
    alarm = send(disaster, "Field-Tanaka", EXTREME)
    db.execute("UPDATE field_reports SET review_block = 2 WHERE id = %s", (alarm,))
    # Review 2 was held and the council set it aside (as cycle.blocks reads it back).
    real = cycle.blocks(disaster)
    monkeypatch.setattr(cycle, "blocks", lambda d: real + [{"block": 2, "decision": {"outcome": review.SET_ASIDE}}])
    assert [r["id"] for r in intake.usable(disaster)] == [first]
    shown = {r["id"]: r["set_aside"] for r in intake.reports(disaster)}
    assert shown == {first: False, alarm: True}

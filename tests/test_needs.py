"""The need score's record check, without ledger or database: what the agents may say, and that
nothing they say can move a score."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import registry
from app.needs import assess, check, check_llm
from app.needs.check import Objection, ScriptedVoice, Sighting
from app.rules import engine as rules_engine

ROOT = Path(__file__).resolve().parent.parent
RULES = rules_engine.load_rules(ROOT / "rules.yaml")
SPECIALISTS, CHALLENGER = check.config(RULES)
FUJITA, FUJITA_RECORD = registry.SITUATIONS[5], registry.CONDITIONS[5]   # 81, alone, fourth floor without a lift
OKADA, OKADA_RECORD = registry.SITUATIONS[0], registry.CONDITIONS[0]     # wheelchair; his sister has no car
LIFT = "lives alone on the fourth floor of a building without a lift"


def look(situation=FUJITA, recorded=FUJITA_RECORD, voice=None):
    return check.run(check.build_case("abc123", situation, recorded, RULES), SPECIALISTS, CHALLENGER,
                     voice or ScriptedVoice())


def said(result, kind):
    return [m.content for m in result.messages if m.content["kind"] == kind]


def status(result):
    return {f["code"]: f["status"] for f in result.findings}


def _households():
    os.environ.setdefault("REGISTRY_SALT", "test-salt")
    return registry.synthetic_households()


def test_the_checkers_are_three_subjects_and_one_contradictor():
    assert [m.role for m in SPECIALISTS] == ["health", "isolation", "access"] and CHALLENGER.role == "challenger"
    with pytest.raises(ValueError):
        check.config({"needs": {"conditions": {}, "checkers": [{"name": "A", "role": "challenger"},
                                                               {"name": "B", "role": "challenger"}]}})
    # Every published condition has a scripted phrase, and the other way round.
    assert set(check.PATTERNS) == set(RULES["needs"]["conditions"])


def test_every_synthetic_household_has_a_paragraph_and_a_record_of_published_conditions():
    assert len(registry.SITUATIONS) == len(registry.CONDITIONS) == 30 and len(set(registry.SITUATIONS)) == 30
    rows = _households()
    assert [r["situation"] for r in rows[:30]] == registry.SITUATIONS
    assert all(set(r["conditions"]) <= set(RULES["needs"]["conditions"]) for r in rows)
    assert all("category" not in r and "need" not in r for r in rows)


def test_a_record_the_paragraph_supports_passes_with_every_quote_in_the_paragraph():
    result = look()
    assert result.consistent and result.flags == []
    assert status(result) == {code: "supported" for code in FUJITA_RECORD}
    assert any(LIFT in f["quote"] for f in result.findings if f["code"] == "no_lift")
    for m in result.messages:
        quote = m.content.get("quote")
        assert not quote or check.quoted(quote, FUJITA)
    assert said(result, "brief")[0]["recorded"] == sorted(FUJITA_RECORD)
    assert "changes no score and no amount" in said(result, "result")[0]["summary"]
    # Same paragraph and record, same check, same hash.
    assert look().transcript_hash() == result.transcript_hash() and len(result.transcript_hash()) == 64
    assert look(recorded=FUJITA_RECORD[:-1]).transcript_hash() != result.transcript_hash()


def test_a_condition_on_record_that_the_paragraph_does_not_show_is_flagged():
    result = look(recorded=FUJITA_RECORD + ["wheelchair"])
    assert not result.consistent and [f["code"] for f in result.flags] == ["wheelchair"]
    assert result.flags[0]["status"] == "unsupported" and "nothing in the paragraph shows it" in result.flags[0]["why"]


def test_a_condition_the_paragraph_shows_that_is_not_on_record_is_flagged():
    result = look(recorded=[c for c in FUJITA_RECORD if c != "no_lift"])
    assert [(f["code"], f["status"]) for f in result.flags] == [("no_lift", "unrecorded")]


def test_the_two_wrong_records_of_the_registry_are_the_only_ones_flagged():
    flagged = {}
    for number, row in enumerate(_households()[:30], 1):
        result = look(row["situation"], row["conditions"])
        if not result.consistent:
            flagged[number] = [(f["code"], f["status"]) for f in result.flags]
    assert flagged == {10: [("chronic_condition", "unsupported")], 15: [("low_income", "unrecorded")]}


def test_the_contradictor_sets_aside_words_that_are_about_somebody_else():
    result = look(OKADA, OKADA_RECORD)
    objection = next(o for o in said(result, "objection") if o["code"] == "no_car")
    assert not objection["agrees"] and "somebody else" in objection["note"]
    assert "no_car" not in status(result) and result.consistent     # not on record, and not shown either


def test_a_check_cannot_move_the_score():
    # The score is a function of the registry's record alone. Whatever a check finds, and
    # whatever voice runs it, the score and the grant are the ones the record gives.
    row = _households()[9]                                          # household 10: its record is flagged
    before = rules_engine.need_breakdown(row["members"], row["prior_disasters"], row["conditions"], RULES)
    assert not look(row["situation"], row["conditions"]).consistent
    assert rules_engine.need_breakdown(row["members"], row["prior_disasters"], row["conditions"], RULES) == before
    assert not hasattr(check.Check, "score") and "score" not in {f for f in check.Check.__dataclass_fields__}


class Fixed:
    """A voice that says what the test tells it to."""
    name = "test-voice"

    def __init__(self, sightings, objections=None):
        self._sightings, self._objections = sightings, objections or {}

    def read(self, member, case):
        return {code: self._sightings.get(code, Sighting(False)) for code, _ in case.of(member.role)}

    def contest(self, member, case, sightings):
        return {code: self._objections.get(code, Objection(True, "Fine.")) for code in sightings}


def test_a_sighting_that_quotes_words_the_paragraph_does_not_contain_counts_for_nothing():
    voice = Fixed({"wheelchair": Sighting(True, "She has used a wheelchair since her fall.", "Invented."),
                   "no_lift": Sighting(True, LIFT, "Stated.")})
    result = look(recorded=["wheelchair", "no_lift"], voice=voice)
    struck = next(s for s in said(result, "sighting") if s["code"] == "wheelchair")
    assert not struck["shown"] and "not in the paragraph word for word" in struck["corrected"]
    assert status(result) == {"wheelchair": "unsupported", "no_lift": "supported"}
    # A quote must be a phrase of the paragraph, not a word that could be anywhere.
    assert not check.quoted("a widow", FUJITA) and check.quoted("  She WALKS with a cane ", FUJITA)


def test_a_contested_condition_does_not_stand():
    voice = Fixed({"no_lift": Sighting(True, LIFT, "Stated."), "rarely_outside": Sighting(True, "goes out twice a week")},
                  {"rarely_outside": Objection(False, "Twice a week is not seldom.")})
    result = look(recorded=["rarely_outside"], voice=voice)
    assert status(result) == {"rarely_outside": "unsupported", "no_lift": "unrecorded"}
    assert "contested: Twice a week is not seldom." in result.flags[0]["why"]


class FakeModel:
    """Stands in for the Anthropic client: records each request, answers from a script."""

    def __init__(self, answer):
        self.answer, self.requests = answer, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        self.requests.append(request)
        reply = self.answer(request)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(stop_reason="end_turn", model="claude-test",
                               content=[SimpleNamespace(type="text", text=json.dumps(reply))])


def test_a_model_voice_reads_the_paragraph_and_the_code_still_checks_and_compares():
    def answer(request):
        codes = request["output_config"]["format"]["schema"]["properties"]
        if "agrees" in next(iter(codes.values()))["properties"]:
            return {code: {"agrees": True, "note": "Stated."} for code in codes}
        out = {code: {"shown": False, "quote": "", "note": ""} for code in codes}
        if "no_lift" in out:
            out["no_lift"] = {"shown": True, "quote": LIFT, "note": "Stated."}
            out["wooden_house"] = {"shown": True, "quote": "an old wooden house by the river", "note": "Invented."}
        return out

    model = FakeModel(answer)
    result = look(recorded=["no_lift"], voice=check_llm.ModelVoice("claude-test", client=model))
    assert len(model.requests) == 4                      # three specialists, then the contradictor
    assert all(FUJITA in r["messages"][0]["content"] for r in model.requests)
    assert result.voice == "claude-test" and status(result) == {"no_lift": "supported"} and result.consistent
    assert any(s["code"] == "wooden_house" and s.get("corrected") for s in said(result, "sighting"))


def test_a_model_that_fails_falls_back_to_the_scripted_rules_and_the_record_says_so():
    result = look(voice=check_llm.ModelVoice("claude-test", client=FakeModel(lambda r: TimeoutError("slow"))))
    assert status(result) == status(look())
    assert all("the model did not answer: TimeoutError" in s["voice"] for s in said(result, "sighting"))


def test_the_voice_is_scripted_unless_a_credential_is_configured(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("NEEDS_VOICE", raising=False)
    assert isinstance(check_llm.voice(), ScriptedVoice)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    monkeypatch.setenv("NEEDS_VOICE", "scripted")
    assert isinstance(check_llm.voice(), ScriptedVoice)


def _record(result):
    return json.loads(json.dumps({"transcript": [m.to_dict() for m in result.messages],
                                  "transcript_hash": result.transcript_hash(), "findings": result.findings,
                                  "consistent": result.consistent}))


def test_a_stored_check_can_be_checked_against_itself():
    row = _record(look(recorded=FUJITA_RECORD + ["wheelchair"]))
    assert assess.problems(row) == []
    assert assess.problems(dict(row, consistent=True)) == ["the findings on file are not the ones of the check"]
    edited = json.loads(json.dumps(row))
    edited["transcript"][1]["content"]["note"] = "Rewritten afterwards."
    assert assess.problems(edited) == ["the check on file is not the one that was hashed"]


def test_the_anchor_digest_does_not_depend_on_the_order_of_the_households():
    one, two = ("aa", "t1", "c1"), ("bb", "t2", "c2")
    assert assess.leaves_digest([one, two]) == assess.leaves_digest([two, one])
    assert assess.leaves_digest([one, two]) != assess.leaves_digest([one, ("bb", "t3", "c2")])

"""The need committee, without ledger or database: what the agents may say, and what the code
does whatever they say."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import registry
from app.needs import assess, committee, committee_llm
from app.needs.committee import Answer, Claim, Objection, ScriptedVoice, Verdict
from app.rules import engine as rules_engine

ROOT = Path(__file__).resolve().parent.parent
RULES = rules_engine.load_rules(ROOT / "rules.yaml")
SPECIALISTS, CHALLENGER = committee.config(RULES)
FUJITA = registry.SITUATIONS[5]   # 81, widow, alone, fourth floor without a lift, no car
NAKANO = registry.SITUATIONS[7]   # 79, alone, insulin, but a generator, a home helper, neighbours with a key
OFFICE = registry.SITUATIONS[13]  # 35, alone, healthy, insured, parents close


def case(situation=FUJITA, members=1, prior=0):
    return committee.build_case("abc123", "JP-27-104", members, prior, situation, RULES)


def sit(situation=FUJITA, voice=None, **kw):
    return committee.run(case(situation, **kw), SPECIALISTS, CHALLENGER, voice or ScriptedVoice())


def said(assessment, kind):
    return [m for m in assessment.messages if m.content["kind"] == kind]


def test_the_committee_is_three_subjects_and_one_contradictor():
    assert [m.role for m in SPECIALISTS] == ["health", "isolation", "access"]
    assert CHALLENGER.role == "challenger"
    two = {"needs": {"committee": [{"name": "A", "role": "challenger"}, {"name": "B", "role": "challenger"}]}}
    with pytest.raises(ValueError):
        committee.config(two)


def test_every_synthetic_household_has_its_own_paragraph():
    assert len(registry.SITUATIONS) == 30 and len(set(registry.SITUATIONS)) == 30
    assert all(len(s.split()) >= 30 for s in registry.SITUATIONS)
    rows = _households()
    assert [r["situation"] for r in rows[:30]] == registry.SITUATIONS and all(r["situation"] for r in rows)
    assert all("category" not in r for r in rows)


def test_a_scripted_discussion_is_traceable_to_the_paragraph():
    a = sit()
    brief, decision = a.messages[0].content, a.messages[-1].content
    assert brief["kind"] == "brief" and FUJITA in brief["text"] and decision["kind"] == "decision"
    claims = {m.sender: m.content for m in said(a, "claim")}
    assert set(claims) == {"Health", "Isolation", "Access"}
    # Each agent names what it rests on, and every quote is in the paragraph word for word.
    assert "walks with an aid" in claims["Health"]["argument"] and "aged 80 or more" in claims["Health"]["argument"]
    assert any("fourth floor of a building without a lift" in q for q in claims["Access"]["quotes"])
    for m in a.messages:
        for q in m.content.get("quotes", []):
            assert committee.quoted(q, FUJITA)
    assert decision["cited"] and all(committee.quoted(q, FUJITA) for q in decision["cited"])
    # Same paragraph, same discussion, same hash.
    assert sit().transcript_hash() == a.transcript_hash() and len(a.transcript_hash()) == 64
    assert sit(NAKANO).transcript_hash() != a.transcript_hash()


def test_the_score_never_leaves_the_band_around_the_baseline():
    a = sit()
    d = a.messages[-1].content
    assert d["baseline"] == 45 and (d["low"], d["high"]) == (25, 65)
    assert d["total"] > 20 and d["held_by_band"] and a.score == 65  # +28 asked, +20 is the band
    for i, row in enumerate(_households()):
        got = committee.run(committee.build_case(str(i), row["zone_code"], row["members"], row["prior_disasters"],
                                                 row["situation"], RULES), SPECIALISTS, CHALLENGER, ScriptedVoice())
        base, _ = rules_engine.need_baseline(row["members"], row["prior_disasters"], RULES)
        assert base - 20 <= got.score <= base + 20
        assert all(abs(v) <= 10 for v in got.adjustments.values())


def _households():
    import os
    os.environ.setdefault("REGISTRY_SALT", "test-salt")
    return registry.synthetic_households()


def test_the_contradictor_brings_a_figure_down_and_the_specialist_answers():
    a = sit(NAKANO)
    challenge = {m.content["to"]: m.content for m in said(a, "challenge")}
    assert challenge["Health"]["agrees"]                       # insulin: nothing speaks against it
    iso = challenge["Isolation"]
    assert not iso["agrees"] and iso["counter"] < iso["claimed"]
    assert any("home helper" in q for q in iso["quotes"])      # what the specialist had left out
    answer = next(m.content for m in said(a, "answer") if m.sender == "Isolation")
    assert iso["counter"] <= answer["final"] <= iso["claimed"]
    verdict = next(m.content for m in said(a, "verdict") if m.content["to"] == "Isolation")
    assert verdict["accepts"] and a.adjustments["Isolation"] == answer["final"]
    assert a.messages[-1].content["adjustments"]["Isolation"]["how"] == "agreed after the specialist's answer"


def test_a_household_that_is_doing_well_goes_below_its_baseline():
    a = sit(OFFICE)
    assert a.score < 45 and a.adjustments["Health"] < 0 and a.adjustments["Access"] < 0


class Fixed:
    """A voice that says what the test tells it to."""
    name = "test-voice"

    def __init__(self, claims, objections=None, answers=None, verdicts=None):
        self._claims, self._objections = claims, objections or {}
        self._answers, self._verdicts = answers or {}, verdicts or {}

    def claim(self, member, case):
        return self._claims.get(member.name, Claim(0, (), "Nothing."))

    def challenge(self, member, case, claims):
        return {n: self._objections.get(n, Objection(True, c.delta, (), "Fine.")) for n, (_, c) in claims.items()}

    def answer(self, member, case, claim, objection):
        return self._answers[member.name]

    def verdicts(self, member, case, exchanges):
        return {n: self._verdicts.get(n, Verdict(False, "No.")) for n in exchanges}


LIFT = "lives alone on the fourth floor of a building without a lift"


def test_an_argument_that_quotes_words_the_paragraph_does_not_contain_counts_for_nothing():
    a = sit(voice=Fixed({"Health": Claim(9, ("She has advanced cancer and no treatment.",), "Very ill."),
                         "Access": Claim(6, (LIFT, "The stairs are icy in winter."), "Stairs.")}))
    health, access = (next(m.content for m in said(a, "claim") if m.sender == n) for n in ("Health", "Access"))
    assert health["delta"] == 0 and health["quotes"] == [] and "not counted" in " ".join(health["corrected"])
    assert access["delta"] == 6 and access["quotes"] == [LIFT] and "1 quote struck" in access["corrected"][0]
    assert a.score == 51
    # A quote must be a phrase of the paragraph, not a word that could be anywhere.
    assert not committee.quoted("a widow", FUJITA) and committee.quoted("  She WALKS with a cane ", FUJITA)


def test_one_agent_cannot_move_the_score_past_its_own_limit():
    a = sit(voice=Fixed({"Access": Claim(40, (LIFT,), "Everything.")}))
    assert a.adjustments == {"Health": 0, "Isolation": 0, "Access": 10} and a.score == 55


def test_the_contradictor_can_only_bring_a_figure_closer_to_zero():
    up = Fixed({"Access": Claim(4, (LIFT,), "Stairs.")},
               {"Access": Objection(False, 9, ("She walks with a cane",), "It is worse than that.")})
    assert sit(voice=up).adjustments["Access"] == 4            # an objection upwards is no objection
    flip = Fixed({"Access": Claim(4, (LIFT,), "Stairs.")},
                 {"Access": Objection(False, -8, ("She walks with a cane",), "It is the opposite.")},
                 {"Access": Answer(0, (), "Agreed.")})
    assert sit(voice=flip).adjustments["Access"] == 0          # at most down to zero, never past it
    unquoted = Fixed({"Access": Claim(4, (LIFT,), "Stairs.")},
                     {"Access": Objection(False, 0, ("She is rich.",), "She does not need it.")})
    a = sit(voice=unquoted)
    assert a.adjustments["Access"] == 4
    assert "rests on no words" in " ".join(said(a, "challenge")[0].content["corrected"])


def test_without_agreement_the_facilitator_takes_the_middle():
    voice = Fixed({"Access": Claim(10, (LIFT,), "Stairs.")},
                  {"Access": Objection(False, 2, ("Her daughter lives in Nagoya and visits once a month",), "Help.")},
                  {"Access": Answer(8, (LIFT,), "I hold.")})
    a = sit(voice=voice)
    assert a.adjustments["Access"] == 5 and "no agreement" in a.messages[-1].content["adjustments"]["Access"]["how"]
    voice._answers["Access"] = Answer(50, (), "More.")         # an answer cannot go above the first claim
    assert sit(voice=voice).adjustments["Access"] == 6         # middle of 10 and 2
    voice._answers["Access"] = Answer(2, (), "You are right.")
    a = sit(voice=voice)
    assert a.adjustments["Access"] == 2 and not said(a, "verdict")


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


def test_a_model_voice_plays_the_roles_and_the_code_still_checks_and_settles():
    def answer(request):
        prompt = request["messages"][0]["content"]
        fields = request["output_config"]["format"]["schema"]["properties"]
        if "delta" in fields:
            if "Subject: access" in prompt:
                return {"delta": 9, "quotes": [LIFT, "an invented sentence about her stairs"], "argument": "Stairs."}
            return {"delta": 0, "quotes": [], "argument": "Nothing on my subject."}
        if "final" in fields:
            return {"final": 7, "quotes": [LIFT], "argument": "A visit a month does not carry her down."}
        if "agrees" in fields["Access"]["properties"]:
            return {"Access": {"agrees": False, "counter": 5, "argument": "She is not without family.",
                               "quotes": ["Her daughter lives in Nagoya and visits once a month"]}}
        return {"Access": {"accepts": True, "argument": "Fair."}}

    model = FakeModel(answer)
    a = sit(voice=committee_llm.ModelVoice("claude-test", client=model))
    assert len(model.requests) == 6                      # three claims, one challenge, one answer, one verdict
    assert all(FUJITA in r["messages"][0]["content"] for r in model.requests)
    assert a.voice == "claude-test" and a.adjustments == {"Health": 0, "Isolation": 0, "Access": 7} and a.score == 52
    claim = next(m.content for m in said(a, "claim") if m.sender == "Access")
    assert claim["quotes"] == [LIFT] and claim["voice"] == "claude-test"


def test_a_model_that_fails_falls_back_to_the_scripted_rules_and_the_record_says_so():
    a = sit(voice=committee_llm.ModelVoice("claude-test", client=FakeModel(lambda r: TimeoutError("slow"))))
    assert a.score == sit().score
    assert all("the model did not answer: TimeoutError" in m.content["voice"] for m in said(a, "claim"))


def test_the_voice_is_scripted_unless_a_credential_is_configured(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("NEEDS_VOICE", raising=False)
    assert isinstance(committee_llm.voice(), ScriptedVoice)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    monkeypatch.setenv("NEEDS_VOICE", "scripted")
    assert isinstance(committee_llm.voice(), ScriptedVoice)


def _record(a):
    c = a.case
    return {"transcript": json.loads(json.dumps([m.to_dict() for m in a.messages])),
            "transcript_hash": a.transcript_hash(), "score": a.score, "low": c.low, "high": c.high}


def test_a_stored_discussion_can_be_checked_against_itself():
    row = _record(sit(NAKANO))
    assert assess.problems(row) == []
    raised = dict(row, score=65)
    assert any("not the baseline plus" in p for p in assess.problems(raised))
    edited = json.loads(json.dumps(row))
    edited["transcript"][1]["content"]["argument"] = "Rewritten afterwards."
    assert assess.problems(edited) == ["the discussion on file is not the one that was hashed"]


def test_the_anchor_digest_does_not_depend_on_the_order_of_the_households():
    one, two = ("aa", 58.0, "t1", "c1"), ("bb", 41, "t2", "c2")
    assert assess.leaves_digest([one, two]) == assess.leaves_digest([two, one])
    assert assess.leaves_digest([one, two]) != assess.leaves_digest([one, ("bb", 42, "t2", "c2")])

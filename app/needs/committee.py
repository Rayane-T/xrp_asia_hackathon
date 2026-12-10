"""The need committee: a group of agents that discusses how much one household needs help.

The registry holds a few variables for each household (members, zone, earlier disasters) and a
paragraph that describes its situation in plain words. The rules turn the variables into a
baseline need score (rules.engine.need_baseline). This committee reads the paragraph and moves
that score, and it is built so that the discussion can be traced and defended afterwards:

  1. Each specialist (health, isolation, access) proposes an adjustment for its own subject and
     quotes the words of the paragraph it rests on.
  2. The contradictor looks for exaggeration: it reads each adjustment against the paragraph,
     quotes what was left out and proposes a smaller figure. It can never raise a score.
  3. Each specialist it contested answers: it comes down, or holds and says why. The
     contradictor accepts the answer or not.
  4. The facilitator settles and adds up. It is plain code, like the facilitator of the hold
     council (app/oracle/council.py), which this module follows.

What the agents cannot do, whatever voice speaks for them:
  - argue from anything but the paragraph: a quote that is not in it word for word is struck,
    and an adjustment left with no quote counts for nothing;
  - move the score freely: one agent moves it by `per_agent` at most, and the result stays
    inside `band` around the baseline. The same band is enforced again where the money is
    computed (rules.engine.need_score);
  - settle or count: where the contradictor and a specialist do not agree, the facilitator takes
    the middle of their last two figures.

The module is pure: no ledger, no database, no key. An agent speaks through a Voice.
ScriptedVoice reads the paragraph with a published list of phrases and is deterministic, so
tests and the demo need no network. ModelVoice (committee_llm.py) asks a language model to play
the same roles. The paragraph and the transcript are personal data and stay off the ledger; only
their hashes go on it (see assess.py).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

from app.oracle.agents import Message
from app.oracle.council import transcript_hash
from app.rules import engine as rules_engine

SPECIALISTS = ("health", "isolation", "access")
CHALLENGER = "challenger"
FACILITATOR = "Facilitator"
MIN_QUOTE = 12  # characters: a quote is a phrase, not a word that could be anywhere
MAX_QUOTES = 3
MAX_ARGUMENT = 900


# ---------------------------------------------------------------- who sits on the committee
@dataclass(frozen=True)
class Member:
    name: str
    role: str  # health | isolation | access | challenger
    mandate: str


def config(rules: Mapping[str, Any]) -> Tuple[List[Member], Member]:
    """The committee as published in the rules: (specialists, the contradictor)."""
    members = [Member(str(m["name"]), str(m["role"]), str(m.get("mandate", "")))
               for m in rules["needs"]["committee"]]
    if len({m.name for m in members}) != len(members) or any(m.name == FACILITATOR for m in members):
        raise ValueError("committee members need distinct names")
    if any(m.role not in SPECIALISTS + (CHALLENGER,) for m in members):
        raise ValueError(f"a committee member's role is one of {', '.join(SPECIALISTS)} or {CHALLENGER}")
    challengers = [m for m in members if m.role == CHALLENGER]
    specialists = [m for m in members if m.role != CHALLENGER]
    if len(challengers) != 1 or not specialists:
        raise ValueError("the committee needs at least one specialist and exactly one contradictor")
    return specialists, challengers[0]


# ---------------------------------------------------------------- what the discussion is about
@dataclass(frozen=True)
class Case:
    """What every agent reads about one household. No name, no address, no identifier but a label."""
    household: str
    zone: str
    members: int
    prior_disasters: int
    situation: str
    baseline: float
    basis: Tuple[str, ...]  # what the baseline is made of
    low: float  # the band: the score ends between low and high
    high: float
    per_agent: float

    def digest(self) -> str:
        """What this discussion was about. A score is valid for exactly this paragraph and these variables."""
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def text(self) -> str:
        return (f"Household {self.household}, zone {self.zone}: {self.members} member"
                f"{'' if self.members == 1 else 's'}, {self.prior_disasters} earlier disaster"
                f"{'' if self.prior_disasters == 1 else 's'} on record.\n"
                f"Baseline need score from the rules: {self.baseline:g} ({', '.join(self.basis)}).\n"
                f"The committee may settle between {self.low:g} and {self.high:g}; one agent moves the "
                f"score by {self.per_agent:g} at most.\nSituation, as recorded:\n{self.situation}")


def build_case(household: str, zone: str, members: int, prior_disasters: int, situation: str,
               rules: Mapping[str, Any]) -> Case:
    baseline, basis = rules_engine.need_baseline(members, prior_disasters, rules)
    low, high = rules_engine.need_bounds(baseline, rules)
    return Case(household, zone, int(members), int(prior_disasters), " ".join(str(situation).split()),
                baseline, tuple(basis), low, high, float(rules["needs"]["per_agent"]))


def _plain(text: str) -> str:
    text = str(text).replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return " ".join(text.split()).strip(" \"'.,;:").lower()


def quoted(quote: str, situation: str) -> bool:
    """Is this quote in the paragraph, word for word? Case, spacing and the punctuation around it aside."""
    wanted = _plain(quote)
    return len(wanted) >= MIN_QUOTE and wanted in _plain(situation)


def sentences(situation: str) -> List[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", " ".join(situation.split())) if s.strip()]


# ---------------------------------------------------------------- what an agent says
@dataclass(frozen=True)
class Claim:
    """A specialist's adjustment for its own subject, in points, and the words it rests on."""
    delta: float
    quotes: Tuple[str, ...]
    argument: str
    voice: str = "scripted"


@dataclass(frozen=True)
class Objection:
    """The contradictor on one claim: it agrees, or proposes a figure closer to zero."""
    agrees: bool
    counter: float
    quotes: Tuple[str, ...]
    argument: str
    voice: str = "scripted"


@dataclass(frozen=True)
class Answer:
    """A specialist's answer to an objection: its last figure, between the counter and its claim."""
    final: float
    quotes: Tuple[str, ...]
    argument: str
    voice: str = "scripted"


@dataclass(frozen=True)
class Verdict:
    accepts: bool
    argument: str
    voice: str = "scripted"


class Voice(Protocol):
    def claim(self, member: Member, case: Case) -> Claim: ...

    def challenge(self, member: Member, case: Case, claims: Mapping[str, Tuple[Member, Claim]]
                  ) -> Mapping[str, Objection]:
        """One objection (or agreement) per claim, keyed by the specialist's name."""

    def answer(self, member: Member, case: Case, claim: Claim, objection: Objection) -> Answer: ...

    def verdicts(self, member: Member, case: Case,
                 exchanges: Mapping[str, Tuple[Member, Claim, Objection, Answer]]) -> Mapping[str, Verdict]:
        """For each answer that did not come all the way down: does the contradictor accept it?"""


def _r1(value: Any) -> float:
    return round(float(value), 1)


def _clip(argument: str) -> str:
    text = " ".join(str(argument).split())
    return text if len(text) <= MAX_ARGUMENT else text[:MAX_ARGUMENT].rstrip() + " …"


def _kept(quotes: Sequence[str], case: Case) -> Tuple[Tuple[str, ...], int]:
    """(the quotes that are in the paragraph, how many were struck)."""
    kept: List[str] = []
    for q in quotes:
        q = " ".join(str(q).split())
        if quoted(q, case.situation) and _plain(q) not in {_plain(k) for k in kept}:
            kept.append(q)
    return tuple(kept[:MAX_QUOTES]), sum(1 for q in quotes if not quoted(str(q), case.situation))


def _between(value: float, a: float, b: float) -> float:
    return min(max(value, min(a, b)), max(a, b))


def checked_claim(claim: Claim, case: Case) -> Tuple[Claim, List[str]]:
    """The claim as the record takes it, and what the facilitator had to correct."""
    notes: List[str] = []
    quotes, struck = _kept(claim.quotes, case)
    if struck:
        notes.append(f"{struck} quote{'' if struck == 1 else 's'} struck: not in the paragraph word for word")
    delta = _r1(claim.delta)
    if abs(delta) > case.per_agent:
        notes.append(f"{delta:+g} brought back to the {case.per_agent:g} points one agent may move the score")
        delta = _between(delta, -case.per_agent, case.per_agent)
    if delta and not quotes:
        notes.append(f"{delta:+g} not counted: it rests on no words of the paragraph")
        delta = 0.0
    return Claim(delta, quotes, _clip(claim.argument), claim.voice), notes


def checked_objection(objection: Objection, claim: Claim, case: Case) -> Tuple[Objection, List[str]]:
    notes: List[str] = []
    quotes, struck = _kept(objection.quotes, case)
    if objection.agrees:
        return Objection(True, claim.delta, quotes, _clip(objection.argument), objection.voice), notes
    if struck:
        notes.append(f"{struck} quote{'' if struck == 1 else 's'} struck: not in the paragraph word for word")
    counter = _between(_r1(objection.counter), 0.0, claim.delta)  # towards zero only: it never raises
    if counter != _r1(objection.counter):
        notes.append("counter-proposal brought back between zero and the claim")
    if not quotes:
        notes.append("objection not counted: it rests on no words of the paragraph")
        return Objection(True, claim.delta, (), _clip(objection.argument), objection.voice), notes
    if counter == claim.delta:
        return Objection(True, claim.delta, quotes, _clip(objection.argument), objection.voice), notes
    return Objection(False, counter, quotes, _clip(objection.argument), objection.voice), notes


def checked_answer(answer: Answer, claim: Claim, objection: Objection, case: Case) -> Answer:
    quotes, _ = _kept(answer.quotes, case)
    final = _between(_r1(answer.final), objection.counter, claim.delta)
    return Answer(final, quotes or claim.quotes, _clip(answer.argument), answer.voice)


# ---------------------------------------------------------------- the scripted voice
# What the scripted agents look for: (pattern, points, why it matters). Published with the code,
# so anyone can recompute a scripted discussion from the paragraph. `raises` is what a specialist
# counts. `eases` is what speaks the other way: the contradictor holds it against a raise, and a
# specialist that finds nothing to raise counts it as a (smaller) reduction.
Finding = Tuple[str, float, str]
LEXICON: Dict[str, Dict[str, List[Finding]]] = {
    "health": {
        "raises": [
            (r"bedridden", 9, "bedridden: cannot leave without being carried"),
            (r"oxygen", 9, "depends on oxygen equipment"),
            (r"dialysis", 8, "dialysis several times a week cannot be skipped"),
            (r"dementia", 8, "dementia: cannot be left alone or follow instructions"),
            (r"wheelchair", 6, "uses a wheelchair"),
            (r"\bblind\b", 6, "blind"),
            (r"intellectual disability", 6, "a disability that makes a shelter very hard"),
            (r"\bdeaf\b|hard of hearing", 5, "does not hear sirens or announcements"),
            (r"insulin", 5, "insulin, which must be kept cold"),
            (r"heart condition|lung disease", 5, "a chronic condition"),
            (r"asthma|nebuliser", 5, "a child's asthma treated with a powered device"),
            (r"newborn|bab(y|ies) of|caesarean", 5, "an infant, or a mother just out of surgery"),
            (r"walks with a (cane|frame|stick)", 4, "walks with an aid"),
            (r"(?<![\d.])[89]\d(?![\d.])", 4, "aged 80 or more"),
            (r"\bstroke\b", 3, "after a stroke"),
            (r"back pain", 2, "the carer's own health"),
        ],
        "eases": [(r"in good health|\bis fit\b|who is fit", 4, "described as in good health")],
    },
    "isolation": {
        "raises": [
            (r"no family (he|she) is in touch with|no (family|relatives) in", 5, "no family within reach"),
            (r"speaks? little Japanese", 5, "warnings and forms are in a language they read poorly"),
            (r"single (mother|father)", 5, "one adult for all the children"),
            (r"cares for (her|him) (alone|full-time)|only guide", 4, "one carer and nobody to take over"),
            (r"rarely leaves|goes out twice a week", 4, "seldom outside: nobody would notice quickly"),
            (r"refused to evacuate", 4, "did not leave last time"),
            (r"since their parents died", 4, "children raised by a grandparent alone"),
            (r"liv(es|ing) alone", 3, "lives alone, counted here for what it means in an evacuation"),
            (r"no smartphone|no phone except", 3, "alerts sent to phones do not arrive"),
            (r"knows few people", 3, "no network in the ward yet"),
            (r"looks after the others", 3, "children alone at night"),
            (r"\bwidow", 2, "widowed"),
            (r"away four nights", 2, "one adult often absent"),
            (r"visits once a month|lives in Hokkaido", 2, "the nearest relative is far"),
        ],
        "eases": [
            (r"lives? next door|upstairs in the same building|within walking distance|in the same street|"
             r"lives nearby|twenty minutes away|in the next ward", 4, "family close by"),
            (r"home helper|care worker comes|visiting nurse|day-care centre|volunteer|hold a key|"
             r"employer checks|phones every evening|helps at weekends|neighbour drives", 3,
             "somebody already checks on them"),
            (r"alert app", 2, "receives the city's alerts"),
        ],
    },
    "access": {
        "raises": [
            (r"without a lift", 6, "upper floor without a lift"),
            (r"below sea level", 5, "below sea level"),
            (r"no backup battery|needs electricity|must be kept cold", 4, "a power cut is a medical problem here"),
            (r"lift (in his building )?stops", 4, "the lift stops in a power cut"),
            (r"ground[- ]floor", 4, "ground floor: first to flood"),
            (r"wooden", 4, "wooden house"),
            (r"narrow lane", 4, "emergency vehicles cannot reach the door"),
            (r"welfare|small pension|paid by the day|few savings|little set aside|not paid off|only income", 4,
             "no money to absorb a loss"),
            (r"(beside|near|from) the [A-Z]?\w* ?(river|canal)|floods easily|flooded in 2018|lost its roof", 3,
             "water or wind already reached this home"),
            (r"\bno car\b|no longer drives", 3, "no car"),
            (r"kilometres away", 3, "far from shops"),
        ],
        "eases": [
            (r"generator|raised foundations|reinforced concrete|concrete (block|building)|from 2019|rebuilt in 2015",
             3, "a building made for this"),
            (r"savings|insurance", 3, "money set aside or insured"),
            (r"(?<!no )\bcar\b(?! but)|\bdrives\b(?<!no longer drives)", 2, "a car in the household"),
            (r"minutes' walk|working lift|with a lift", 2, "the way out is short"),
        ],
    },
}


def _find(findings: Sequence[Finding], situation: str) -> List[Tuple[str, float, str]]:
    """(sentence, points, why) for each published phrase the paragraph contains, strongest first."""
    hits = []
    for pattern, points, why in findings:
        for sentence in sentences(situation):
            if re.search(pattern, sentence, re.I):
                hits.append((sentence, float(points), why))
                break
    return sorted(hits, key=lambda h: -h[1])


def _quotes(hits: Sequence[Tuple[str, float, str]]) -> Tuple[str, ...]:
    out: List[str] = []
    for sentence, _, _ in hits:
        if sentence not in out:
            out.append(sentence)
    return tuple(out[:MAX_QUOTES])


def _listed(hits: Sequence[Tuple[str, float, str]], sign: int = 1) -> str:
    return "; ".join(f"{why} ({sign * points:+g})" for _, points, why in hits)


class ScriptedVoice:
    """The roles as plain rules over a published list of phrases. Same paragraph, same discussion."""

    name = "scripted"

    def __init__(self, settle_within: float = 2.0) -> None:
        self.settle_within = float(settle_within)

    def claim(self, member: Member, case: Case) -> Claim:
        lexicon = LEXICON[member.role]
        raises = _find(lexicon["raises"], case.situation)
        if raises:
            total = sum(points for _, points, _ in raises)
            delta = min(total, case.per_agent)
            capped = (f" That adds up to {total:g}; one agent may move the score by {case.per_agent:g} at most."
                      if total > delta else "")
            return Claim(delta, _quotes(raises), f"On {member.role}: {_listed(raises)}.{capped}")
        eases = _find(lexicon["eases"], case.situation)
        if eases:
            delta = -min(sum(points for _, points, _ in eases), case.per_agent)
            return Claim(delta, _quotes(eases),
                         f"Nothing in the paragraph raises the need on {member.role}, and it says the "
                         f"opposite: {_listed(eases, -1)}.")
        return Claim(0.0, (), f"The paragraph says nothing that bears on {member.role}. I leave the score as it is.")

    def challenge(self, member: Member, case: Case, claims: Mapping[str, Tuple[Member, Claim]]
                  ) -> Dict[str, Objection]:
        out: Dict[str, Objection] = {}
        for name, (target, claim) in claims.items():
            eases = _find(LEXICON[target.role]["eases"], case.situation) if claim.delta > 0 else []
            if not eases:
                out[name] = Objection(True, claim.delta, claim.quotes,
                                      "The words quoted carry this figure and nothing in the paragraph "
                                      "speaks against it." if claim.delta else "Nothing to contest.")
                continue
            counter = max(claim.delta - sum(points for _, points, _ in eases), 0.0)
            out[name] = Objection(False, counter, _quotes(eases),
                                  f"{claim.delta:+g} leaves out what the same paragraph says: {_listed(eases, -1)}. "
                                  f"I propose {counter:+g}.")
        return out

    def answer(self, member: Member, case: Case, claim: Claim, objection: Objection) -> Answer:
        final = objection.counter + round((claim.delta - objection.counter) / 2)
        return Answer(final, claim.quotes,
                      f"That is in the paragraph and I had not counted it: I come down from {claim.delta:+g} to "
                      f"{final:+g}. I do not go to {objection.counter:+g}, because what I quoted is still true "
                      "once that help is there.")

    def verdicts(self, member: Member, case: Case,
                 exchanges: Mapping[str, Tuple[Member, Claim, Objection, Answer]]) -> Dict[str, Verdict]:
        out = {}
        for name, (_, _, objection, answer) in exchanges.items():
            near = abs(answer.final - objection.counter) <= self.settle_within
            out[name] = Verdict(near, f"{answer.final:+g} is close enough to what the words carry. Agreed." if near else
                                f"{answer.final:+g} is still more than the words carry. I hold at {objection.counter:+g}.")
        return out


# ---------------------------------------------------------------- the discussion
@dataclass
class Assessment:
    case: Case
    messages: List[Message] = field(default_factory=list)
    adjustments: Dict[str, float] = field(default_factory=dict)  # specialist -> points settled
    score: float = 0.0
    voice: str = "scripted"

    def transcript_hash(self) -> str:
        """Hash of the discussion, brief included: this is what goes on the ledger."""
        return transcript_hash(self.messages)


def run(case: Case, specialists: Sequence[Member], challenger: Member, voice: Voice,
        fallback: Optional[Voice] = None) -> Assessment:
    """Run the discussion to its score. Never raises because a voice failed: an agent whose
    model does not answer speaks from the scripted rules, and the record says so."""
    fallback = fallback or ScriptedVoice()
    out = Assessment(case, voice=getattr(voice, "name", "scripted"))
    label = case.household

    def spoken(method: str, *args: Any) -> Any:
        try:
            return getattr(voice, method)(*args)
        except Exception as exc:  # a model that is down, slow or off the script
            said = getattr(fallback, method)(*args)
            mark = f"scripted (the model did not answer: {type(exc).__name__})"
            if isinstance(said, Mapping):
                return {k: type(v)(**{**asdict(v), "voice": mark}) for k, v in said.items()}
            return type(said)(**{**asdict(said), "voice": mark})

    def record(performative: str, sender: str, content: Dict[str, Any]) -> None:
        out.messages.append(Message(label, performative, sender, content))

    record("INFORM", FACILITATOR, {
        "kind": "brief", "round": 0, "text": case.text(), "baseline": case.baseline, "basis": list(case.basis),
        "low": case.low, "high": case.high, "per_agent": case.per_agent, "case": case.digest()})

    # Round 1: each specialist on its own subject, then the contradictor on each of them.
    claims: Dict[str, Tuple[Member, Claim]] = {}
    for member in specialists:
        claim, notes = checked_claim(spoken("claim", member, case), case)
        claims[member.name] = (member, claim)
        record("INFORM", member.name, {"kind": "claim", "round": 1, "role": member.role, **asdict(claim),
                                       "quotes": list(claim.quotes), **({"corrected": notes} if notes else {})})
    contested = {name: pair for name, pair in claims.items() if pair[1].delta}
    raw = spoken("challenge", challenger, case, contested) if contested else {}
    objections: Dict[str, Objection] = {}
    for name, (member, claim) in contested.items():
        given = raw.get(name) or Objection(True, claim.delta, (), "No objection.", getattr(voice, "name", "scripted"))
        objection, notes = checked_objection(given, claim, case)
        objections[name] = objection
        record("ACCEPT" if objection.agrees else "REJECT", challenger.name, {
            "kind": "challenge", "round": 1, "role": challenger.role, "to": name, "claimed": claim.delta,
            **asdict(objection), "quotes": list(objection.quotes), **({"corrected": notes} if notes else {})})

    # Round 2: the specialists that were contested answer, and the contradictor has the last word.
    exchanges: Dict[str, Tuple[Member, Claim, Objection, Answer]] = {}
    for name, objection in objections.items():
        if objection.agrees:
            continue
        member, claim = claims[name]
        answer = checked_answer(spoken("answer", member, case, claim, objection), claim, objection, case)
        exchanges[name] = (member, claim, objection, answer)
        record("ACCEPT" if answer.final == objection.counter else "PROPOSE", name, {
            "kind": "answer", "round": 2, "role": member.role, "claimed": claim.delta,
            "counter": objection.counter, **asdict(answer), "quotes": list(answer.quotes)})
    open_ = {name: x for name, x in exchanges.items() if x[3].final != x[2].counter}
    verdicts = spoken("verdicts", challenger, case, open_) if open_ else {}
    for name, (_, _, objection, answer) in open_.items():
        verdict = verdicts.get(name) or Verdict(False, "No answer.", getattr(voice, "name", "scripted"))
        verdicts = {**verdicts, name: verdict}
        record("ACCEPT" if verdict.accepts else "REJECT", challenger.name, {
            "kind": "verdict", "round": 2, "role": challenger.role, "to": name, "final": answer.final,
            "counter": objection.counter, "accepts": bool(verdict.accepts),
            "argument": _clip(verdict.argument), "voice": verdict.voice})

    # The facilitator settles each subject and adds up. Plain code: no voice has a say here.
    settled: Dict[str, Dict[str, Any]] = {}
    for name, (member, claim) in claims.items():
        if name not in exchanges:
            how = "not contested" if claim.delta else "no adjustment"
            value = claim.delta
        else:
            _, _, objection, answer = exchanges[name]
            if answer.final == objection.counter:
                how, value = "the specialist came down to the contradictor's figure", answer.final
            elif verdicts[name].accepts:
                how, value = "agreed after the specialist's answer", answer.final
            else:
                how = (f"no agreement: the middle of {answer.final:+g} and {objection.counter:+g}")
                value = _r1((answer.final + objection.counter) / 2)
        settled[name] = {"role": member.role, "claimed": claim.delta, "settled": value, "how": how}
        out.adjustments[name] = value
    total = _r1(sum(out.adjustments.values()))
    wanted = _r1(case.baseline + total)
    out.score = _r1(min(max(wanted, case.low), case.high))
    cited: List[str] = []
    for m in out.messages[1:]:
        for q in m.content.get("quotes", []):
            if q not in cited:
                cited.append(q)
    parts = ", ".join(f"{name} {row['settled']:+g}" for name, row in settled.items())
    summary = (f"Baseline {case.baseline:g} ({', '.join(case.basis)}). Settled adjustments: {parts}, "
               f"{total:+g} in all. " + (
                   f"That would give {wanted:g}, outside the band: the score is held at {out.score:g}."
                   if wanted != out.score else f"Need score {out.score:g}.")
               + f" The committee could settle between {case.low:g} and {case.high:g}.")
    record("PROPOSE", FACILITATOR, {
        "kind": "decision", "round": 2, "baseline": case.baseline, "adjustments": settled, "total": total,
        "score": out.score, "held_by_band": wanted != out.score, "low": case.low, "high": case.high,
        "cited": cited, "summary": summary, "case": case.digest()})
    return out

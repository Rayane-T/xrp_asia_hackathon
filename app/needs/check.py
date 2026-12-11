"""The record check: agents compare the conditions recorded for a household with the paragraph
that describes its situation.

How much a household needs help is fixed arithmetic (rules.engine.need_breakdown): a baseline
from the registry's variables plus the points the published rules give each condition recorded
for it. Nothing in this module can change that score or an amount. What the agents do is check
the record the score is computed from, so that a wrong record is seen:

  1. Each specialist (health, isolation, access) reads the paragraph for the conditions of its
     own subject, says which ones the words show, and quotes them.
  2. The contradictor takes every condition a specialist says is shown and checks that the
     quoted words really state it. It contests the ones that are read into the paragraph.
  3. The facilitator, which is plain code, compares what stands with the record:
       supported    recorded, and the paragraph shows it
       unsupported  recorded, but the paragraph does not show it       -> flagged
       unrecorded   shown by the paragraph, but not in the record     -> flagged
     A flag is a note for whoever keeps the registry. The household is paid on its recorded
     conditions either way, and the record changes only if somebody corrects the registry.

A quote that is not in the paragraph word for word is struck by code, whatever voice produced
it, and a condition left with no quote counts as not shown.

The module is pure: no ledger, no database, no key. An agent speaks through a Voice.
ScriptedVoice looks for published phrases and is deterministic, so tests and the demo need no
network. ModelVoice (check_llm.py) asks a language model to read the same paragraph. The
paragraph and the transcript are personal data and stay off the ledger; only the hash of the
transcript goes on it (see assess.py).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

from app.oracle.agents import Message
from app.oracle.council import transcript_hash

SUBJECTS = ("health", "isolation", "access")
CHALLENGER = "challenger"
FACILITATOR = "Facilitator"
MIN_QUOTE = 12  # characters: a quote is a phrase, not a word that could be anywhere
MAX_NOTE = 500
SUPPORTED, UNSUPPORTED, UNRECORDED = "supported", "unsupported", "unrecorded"


# ---------------------------------------------------------------- who checks
@dataclass(frozen=True)
class Member:
    name: str
    role: str  # health | isolation | access | challenger
    mandate: str


def config(rules: Mapping[str, Any]) -> Tuple[List[Member], Member]:
    """The checkers as published in the rules: (specialists, the contradictor)."""
    members = [Member(str(m["name"]), str(m["role"]), str(m.get("mandate", "")))
               for m in rules["needs"]["checkers"]]
    if len({m.name for m in members}) != len(members) or any(m.name == FACILITATOR for m in members):
        raise ValueError("checkers need distinct names")
    if any(m.role not in SUBJECTS + (CHALLENGER,) for m in members):
        raise ValueError(f"a checker's role is one of {', '.join(SUBJECTS)} or {CHALLENGER}")
    challengers = [m for m in members if m.role == CHALLENGER]
    specialists = [m for m in members if m.role != CHALLENGER]
    if len(challengers) != 1 or not specialists:
        raise ValueError("the check needs at least one specialist and exactly one contradictor")
    subjects = {str(c["subject"]) for c in rules["needs"]["conditions"].values()}
    if subjects - {m.role for m in specialists}:
        raise ValueError("every condition's subject needs a specialist")
    return specialists, challengers[0]


# ---------------------------------------------------------------- what is checked
@dataclass(frozen=True)
class Case:
    """What every agent reads about one household. No name, no address, no identifier but a label."""
    household: str
    situation: str
    recorded: Tuple[str, ...]  # condition codes in the registry
    conditions: Tuple[Tuple[str, str, str], ...]  # (code, subject, label) for every condition of the rules

    def digest(self) -> str:
        """What this check was about: a check is valid for exactly this paragraph, this record, this list."""
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def of(self, subject: str) -> List[Tuple[str, str]]:
        return [(code, label) for code, s, label in self.conditions if s == subject]

    def label(self, code: str) -> str:
        return next((label for c, _, label in self.conditions if c == code), code)

    def text(self) -> str:
        recorded = "; ".join(self.label(c) for c in self.recorded) or "none"
        return f"Household {self.household}.\nConditions on record: {recorded}.\nSituation, as recorded:\n{self.situation}"


def build_case(household: str, situation: str, recorded: Sequence[str], rules: Mapping[str, Any]) -> Case:
    listed = rules["needs"]["conditions"]
    return Case(household, " ".join(str(situation).split()), tuple(sorted(set(recorded or ()))),
                tuple((code, str(c["subject"]), str(c["label"])) for code, c in listed.items()))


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
class Sighting:
    """A specialist on one condition: do the words of the paragraph show it, and which words."""
    shown: bool
    quote: str = ""
    note: str = ""
    voice: str = "scripted"


@dataclass(frozen=True)
class Objection:
    """The contradictor on one sighting: the quoted words state the condition, or they do not."""
    agrees: bool
    note: str = ""
    voice: str = "scripted"


class Voice(Protocol):
    def read(self, member: Member, case: Case) -> Mapping[str, Sighting]:
        """One sighting per condition of the member's subject, keyed by the condition's code."""

    def contest(self, member: Member, case: Case, sightings: Mapping[str, Sighting]) -> Mapping[str, Objection]:
        """One answer per condition the specialists say is shown."""


def _clip(note: str) -> str:
    text = " ".join(str(note).split())
    return text if len(text) <= MAX_NOTE else text[:MAX_NOTE].rstrip() + " …"


def checked(sighting: Sighting, case: Case) -> Tuple[Sighting, str]:
    """The sighting as the record takes it, and what the facilitator had to correct."""
    quote = " ".join(str(sighting.quote).split())
    if sighting.shown and not quoted(quote, case.situation):
        return Sighting(False, "", _clip(sighting.note), sighting.voice), (
            "not counted: the words quoted are not in the paragraph word for word")
    return Sighting(bool(sighting.shown), quote if sighting.shown else "", _clip(sighting.note), sighting.voice), ""


# ---------------------------------------------------------------- the scripted voice
# The phrases the scripted agents look for, one pattern per condition. Published with the code,
# so anyone can redo a scripted check from the paragraph.
PATTERNS: Dict[str, str] = {
    "bedridden": r"bedridden",
    "medical_equipment": r"oxygen|dialysis|nebuliser",
    "dementia": r"dementia",
    "wheelchair": r"wheelchair",
    "blind": r"\bblind\b",
    "cognitive_disability": r"intellectual disability",
    "deaf": r"\bdeaf\b|hard of hearing",
    "cold_medicine": r"must be kept cold",
    "chronic_condition": r"heart condition|lung disease",
    "infant": r"newborn|bab(y|ies) of|caesarean",
    "walking_aid": r"walks with a (cane|frame|stick)",
    "aged_80": r"(?<![\d.])[89]\d(?![\d.])",
    "no_family": r"no family (he|she) is in touch with|no (family|relatives) in",
    "language_barrier": r"speaks? little Japanese",
    "single_parent": r"single (mother|father)",
    "sole_carer": r"cares for (her|him) (alone|full-time)|only guide|since their parents died",
    "rarely_outside": r"rarely leaves|goes out twice a week",
    "no_mobile_phone": r"no smartphone|no phone except",
    "family_nearby": (r"lives? next door|upstairs in the same building|within walking distance|"
                      r"in the same street|lives nearby|twenty minutes away|in the next ward"),
    "regular_visits": r"home helper|care worker comes|visiting nurse|day-care centre|with a volunteer",
    "no_lift": r"without a lift",
    "flood_exposed": r"ground[- ]floor|below sea level",
    "wooden_house": r"wooden",
    "no_vehicle_access": r"narrow lane",
    "low_income": r"welfare|small pension|paid by the day|few savings|little set aside|not paid off|only income",
    "no_car": r"\bno car\b|no longer drives",
    "far_from_shops": r"kilometres away",
    "resilient_building": r"generator|raised foundations|reinforced concrete|concrete (block|building)",
    "savings_or_insurance": r"\bsavings and\b|, savings|insurance",
}
# What the scripted contradictor holds against a sighting: words in the same sentence that take
# the condition back.
TAKEN_BACK: Dict[str, str] = {
    "no_car": r"\b(sister|brother|daughter|son)\b.*\bhas no car\b",  # about a relative, not the household
}


class ScriptedVoice:
    """The roles as plain rules over a published list of phrases. Same paragraph, same check."""

    name = "scripted"

    def read(self, member: Member, case: Case) -> Dict[str, Sighting]:
        out: Dict[str, Sighting] = {}
        for code, _ in case.of(member.role):
            pattern = PATTERNS.get(code)
            hit = next((s for s in sentences(case.situation) if pattern and re.search(pattern, s, re.I)), None)
            out[code] = Sighting(True, hit, "The paragraph says so.") if hit else Sighting(False)
        return out

    def contest(self, member: Member, case: Case, sightings: Mapping[str, Sighting]) -> Dict[str, Objection]:
        out: Dict[str, Objection] = {}
        for code, sighting in sightings.items():
            taken = TAKEN_BACK.get(code)
            if taken and re.search(taken, sighting.quote, re.I):
                out[code] = Objection(False, "These words are about somebody else, not this household.")
            else:
                out[code] = Objection(True, "The words state it.")
        return out


# ---------------------------------------------------------------- the check
@dataclass
class Check:
    case: Case
    messages: List[Message] = field(default_factory=list)
    findings: List[Dict[str, Any]] = field(default_factory=list)  # one per condition recorded or shown
    voice: str = "scripted"

    @property
    def flags(self) -> List[Dict[str, Any]]:
        return [f for f in self.findings if f["status"] != SUPPORTED]

    @property
    def consistent(self) -> bool:
        return not self.flags

    def transcript_hash(self) -> str:
        """Hash of the check, brief included: this is what goes on the ledger."""
        return transcript_hash(self.messages)


def run(case: Case, specialists: Sequence[Member], challenger: Member, voice: Voice,
        fallback: Optional[Voice] = None) -> Check:
    """Run the check to its findings. Never raises because a voice failed: an agent whose model
    does not answer reads with the scripted rules, and the record says so."""
    fallback = fallback or ScriptedVoice()
    out = Check(case, voice=getattr(voice, "name", "scripted"))

    def spoken(method: str, *args: Any) -> Mapping[str, Any]:
        try:
            return dict(getattr(voice, method)(*args))
        except Exception as exc:  # a model that is down, slow or off the script
            mark = f"scripted (the model did not answer: {type(exc).__name__})"
            return {k: type(v)(**{**asdict(v), "voice": mark}) for k, v in getattr(fallback, method)(*args).items()}

    def record(performative: str, sender: str, content: Dict[str, Any]) -> None:
        out.messages.append(Message(case.household, performative, sender, content))

    record("INFORM", FACILITATOR, {"kind": "brief", "round": 0, "text": case.text(),
                                   "recorded": list(case.recorded), "case": case.digest()})

    # Round 1: each specialist reads the paragraph for the conditions of its own subject.
    seen: Dict[str, Tuple[Member, Sighting]] = {}
    for member in specialists:
        said = spoken("read", member, case)
        for code, _ in case.of(member.role):
            sighting, corrected = checked(said.get(code) or Sighting(False, voice=out.voice), case)
            if sighting.shown or corrected or code in case.recorded:
                record("INFORM", member.name, {"kind": "sighting", "round": 1, "role": member.role, "code": code,
                                               "recorded": code in case.recorded, **asdict(sighting),
                                               **({"corrected": corrected} if corrected else {})})
            if sighting.shown:
                seen[code] = (member, sighting)

    # Round 2: the contradictor checks that the quoted words state each condition said to be shown.
    answers = spoken("contest", challenger, case, {code: s for code, (_, s) in seen.items()}) if seen else {}
    contested: Dict[str, str] = {}
    for code, (member, sighting) in seen.items():
        objection = answers.get(code) or Objection(True, "No objection.", out.voice)
        if not objection.agrees:
            contested[code] = _clip(objection.note)
        record("ACCEPT" if objection.agrees else "REJECT", challenger.name, {
            "kind": "objection", "round": 2, "role": challenger.role, "code": code, "to": member.name,
            "agrees": bool(objection.agrees), "note": _clip(objection.note), "voice": objection.voice})

    # The facilitator compares what stands with the record. Plain code: no voice has a say here.
    for code, subject, label in case.conditions:
        stands = code in seen and code not in contested
        if code in case.recorded:
            why = "" if stands else (f"contested: {contested[code]}" if code in contested
                                     else "nothing in the paragraph shows it")
            out.findings.append({"code": code, "subject": subject, "label": label, "why": why,
                                 "status": SUPPORTED if stands else UNSUPPORTED,
                                 "quote": seen[code][1].quote if code in seen else ""})
        elif stands:
            out.findings.append({"code": code, "subject": subject, "label": label, "status": UNRECORDED,
                                 "quote": seen[code][1].quote, "why": "the paragraph shows it and the record does not have it"})
    flags = out.flags
    summary = ("The paragraph supports every condition on record and shows no other." if not flags else
               f"{len(flags)} point{'' if len(flags) == 1 else 's'} to look at: "
               + "; ".join(f"{f['label']} ({f['status']})" for f in flags) + ".")
    record("PROPOSE", FACILITATOR, {
        "kind": "result", "round": 2, "findings": out.findings, "consistent": out.consistent,
        "summary": summary + " The score follows the record: this check changes no score and no amount.",
        "case": case.digest()})
    return out

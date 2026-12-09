"""The hold council: what happens when the automatic rules stop.

A review that ends in a hold (see review.py) is not decided by one coordinator any more. It
goes to the parties concerned, named in rules.yaml: the donors whose money would go out, the
municipality that knows the ground, and the programme coordinator. Each party has an agent.

  1. The agents debate. Each one reads the same brief (the evidence the hold is about and
     what each possible outcome would do), states its party's position and its reason, and
     hears the others. A facilitator looks for the outcome enough parties can accept and
     proposes it; if the first round shows no agreement it puts a compromise to the parties
     and asks again.
  2. The parties sign. The debate is a recommendation and nothing more: no agent holds a key.
     Each party reads what its agent said, what the facilitator proposes, and signs one
     outcome with its own key. The council is an XRPL account with a signer list, so the
     ledger itself refuses a decision that carries too few signatures (see attest.py).

The idea is the "facilitation AI" of Ikeda et al. (AI & Society, 2025): conversational agents
that help members with different views reach an agreement, which is then enforced on chain,
with people kept in the loop for the decision itself.

This module is the debate only, and it is pure: no ledger, no database, no key. An agent
speaks through a Voice. ScriptedVoice applies each party's standing mandate from rules.yaml
and is deterministic, so tests and the demo need no network. ModelVoice (council_llm.py) asks
a language model to argue the same mandate in its own words. Whatever the voice says, the
facilitator's count is plain code: a model can argue, it cannot tally and it cannot sign.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

from app.oracle import fusion, review
from app.oracle.agents import Message
from app.rules.engine import tier_for

OUTCOMES = (review.APPROVE, review.PARTIAL, review.SET_ASIDE)
# From the outcome that pays most to the one that pays least. A tie goes to the more cautious
# one: aid already granted is never taken back, so an error upwards cannot be corrected.
CAUTION = {review.APPROVE: 0, review.PARTIAL: 1, review.SET_ASIDE: 2}
LABEL = {review.APPROVE: "approve in full", review.PARTIAL: "approve one tier now",
         review.SET_ASIDE: "set the reports aside"}
FACILITATOR = "Facilitator"
ROLES = ("donor", "municipality", "coordinator")


# ---------------------------------------------------------------- who sits on the council
@dataclass(frozen=True)
class Party:
    name: str
    account: str  # name of the signing key
    role: str  # donor | municipality | coordinator
    mandate: str
    accepts_gap: float  # widest gap between ground reports and instruments it accepts as it is


def config(rules: Mapping[str, Any]) -> Tuple[List[Party], int, int]:
    """The council as published in the rules: (parties, signatures needed, debate rounds)."""
    cfg = rules["oracle"]["review"]["council"]
    parties = [Party(str(m["name"]), str(m["account"]), str(m["role"]), str(m.get("mandate", "")),
                     float(m.get("accepts_gap", 0))) for m in cfg["members"]]
    quorum = int(cfg["quorum"])
    if len({p.name for p in parties}) != len(parties) or len({p.account for p in parties}) != len(parties):
        raise ValueError("council members need distinct names and distinct signing accounts")
    if any(p.role not in ROLES for p in parties):
        raise ValueError(f"a council member is a {', '.join(ROLES[:-1])} or {ROLES[-1]}")
    if not 1 <= quorum <= len(parties) or len(parties) > 32:
        raise ValueError("the council's quorum must be between 1 and its number of members (32 at most)")
    if quorum * 2 <= len(parties):
        # Two disjoint groups could otherwise sign opposite decisions on the same hold.
        raise ValueError("the council's quorum must be more than half of its members")
    return parties, quorum, max(int(cfg.get("rounds", 2)), 1)


# ---------------------------------------------------------------- what the debate is about
@dataclass(frozen=True)
class ZoneCase:
    zone: str
    before: float  # score in force
    tier_before: int
    instruments: Optional[float]  # mean of the instrument sources, None if both are silent
    reports: Optional[float]
    gap: float  # reports above instruments, 0 if either is missing
    full_score: float  # what approving in full would attest
    tier_full: int
    partial_score: float  # what approving one tier now would attest
    tier_partial: int
    payable: bool  # would the oracle agents sign a payment here if the hold were lifted


@dataclass(frozen=True)
class Brief:
    """The evidence every agent reads. Built from the readings alone, so anyone can rebuild it."""
    disaster_id: str
    hazard: str
    revision: int
    reason: str  # why the review was held, in the rules' own words
    digest: str  # the readings this debate, and any decision that follows, are bound to
    zones: Tuple[ZoneCase, ...]
    options: Tuple[str, ...]  # the outcomes on the table
    stakes: Tuple[str, ...] = ()  # optional context lines (households concerned, pool position)

    @property
    def gap(self) -> float:
        return max((z.gap for z in self.zones), default=0.0)

    @property
    def jump(self) -> int:
        return max((z.tier_full - z.tier_before for z in self.zones), default=0)

    @property
    def payable(self) -> bool:
        return any(z.payable for z in self.zones)

    def text(self) -> str:
        lines = [f"Disaster {self.disaster_id} ({self.hazard}), review {self.revision - 1}.",
                 f"Held because: {self.reason}."]
        for z in self.zones:
            shown = lambda v: "no reading" if v is None else f"{v:g}"  # noqa: E731
            lines.append(
                f"Zone {z.zone}: score in force {z.before:g} (tier {z.tier_before}). Instruments say "
                f"{shown(z.instruments)}, ground reports say {shown(z.reports)}"
                + (f", {z.gap:g} points apart" if z.gap else "") + ". "
                f"Approve in full: score {z.full_score:g}, tier {z.tier_full}. "
                + (f"Approve one tier now: score {z.partial_score:g}, tier {z.tier_partial}. "
                   if review.PARTIAL in self.options else "")
                + ("" if z.payable else "The instruments are below the trigger here, so the oracle agents "
                                         "would sign no payment for this zone whatever is decided."))
        lines.extend(self.stakes)
        lines.append("Aid already granted is never taken back. Outcomes on the table: "
                     + "; ".join(f"{o} ({LABEL[o]})" for o in self.options) + ".")
        return "\n".join(lines)


def build_brief(disaster_id: str, hazard: str, revision: int, previous: Mapping[str, float],
                readings: Mapping[str, Mapping[str, float]], weights: Mapping[str, float],
                rules: Mapping[str, Any], stakes: Sequence[str] = ()) -> Brief:
    held = review.decide(previous, readings, weights, rules)
    if held.outcome != review.HOLD:
        raise ValueError("these readings are not held: there is nothing for the council to decide")
    full = review.decide(previous, readings, weights, rules, review.APPROVE)
    part = review.decide(previous, readings, weights, rules, review.PARTIAL)
    hold_gap = float(rules["oracle"]["review"]["hold_gap"])
    zones = []
    for zone in sorted(set(previous) | {z for values in readings.values() for z in values}):
        sub = {role: readings.get(role, {}).get(zone) for role in fusion.ROLES}
        measured = [sub[r] for r in ("primary", "confirm") if sub[r] is not None]
        instruments = sum(measured) / len(measured) if measured else None
        reports = sub["reports"]
        before = float(previous.get(zone, 0))
        gap = reports - instruments if reports is not None and measured else 0.0
        if zone not in full.raised and gap <= hold_gap:
            continue  # nothing surprising here, and nothing would change: not part of the question
        zones.append(ZoneCase(
            zone, before, tier_for(before, rules)[0], None if instruments is None else round(instruments, 1),
            reports, round(max(gap, 0.0), 1),
            round(full.scores.get(zone, before), 1), tier_for(full.scores.get(zone, before), rules)[0],
            round(part.scores.get(zone, before), 1), tier_for(part.scores.get(zone, before), rules)[0],
            all(v is not None and v >= fusion.TRIGGER for v in sub.values())))
    # The limit of one tier is only an option where it changes something.
    options = tuple(o for o in OUTCOMES if o != review.PARTIAL or part.scores != full.scores)
    return Brief(disaster_id, hazard, revision, held.reason, review.readings_digest(readings),
                 tuple(zones), options, tuple(stakes))


# ---------------------------------------------------------------- what an agent says
@dataclass(frozen=True)
class Position:
    prefers: str
    accepts: Tuple[str, ...]  # every outcome the party could sign, its preference included
    argument: str
    voice: str = "scripted"  # who spoke: 'scripted', or the model's name


def checked(position: Position, brief: Brief) -> Position:
    """A position is only ever one of the outcomes on the table: anything else is refused here,
    whatever voice produced it."""
    if position.prefers not in brief.options:
        raise ValueError(f"not an outcome on the table: {position.prefers!r}")
    accepts = tuple(o for o in brief.options if o in set(position.accepts) | {position.prefers})
    if any(o not in brief.options for o in position.accepts):
        raise ValueError("a position accepts an outcome that is not on the table")
    return Position(position.prefers, accepts, _clip(position.argument), position.voice)


MAX_ARGUMENT = 1500


def _clip(argument: str) -> str:
    """One paragraph, of a length the record can hold. A longer one ends at a sentence, not mid-word."""
    text = " ".join(str(argument).split())
    if len(text) <= MAX_ARGUMENT:
        return text
    cut = text[:MAX_ARGUMENT]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return (cut[:end + 1] if end > MAX_ARGUMENT // 2 else cut.rstrip() + " …")


class Voice(Protocol):
    def speak(self, party: Party, brief: Brief, heard: Sequence[Message],
              proposal: Optional[str] = None) -> Position:
        """The party's position. With `proposal`, the facilitator has put a compromise to the
        parties after a round without agreement: say whether this party can accept it."""


class ScriptedVoice:
    """Each party's standing mandate as plain rules. Deterministic: same brief, same debate."""

    name = "scripted"
    CONCESSION = 15.0  # how far past its own limit a party goes to meet a compromise

    def speak(self, party: Party, brief: Brief, heard: Sequence[Message] = (),
              proposal: Optional[str] = None) -> Position:
        own = self._stance(party, brief, party.accepts_gap)
        if proposal is None or proposal in own.accepts:
            if proposal and proposal != own.prefers:
                return Position(own.prefers, own.accepts,
                                f"It is not our first choice, but we can sign \"{LABEL[proposal]}\".")
            return own
        # A compromise is on the table that the mandate alone does not reach. A party moves a
        # fixed distance past its own limit to meet the others, and no further.
        moved = self._stance(party, brief, party.accepts_gap + self.CONCESSION)
        if proposal in moved.accepts:
            return Position(own.prefers, own.accepts + (proposal,),
                            f"Having heard the others, we move from our first position and can sign "
                            f"\"{LABEL[proposal]}\". We would not go further than that.")
        return Position(own.prefers, own.accepts,
                        f"We heard the others, but \"{LABEL[proposal]}\" is outside our mandate. "
                        + own.argument)

    @staticmethod
    def _stance(party: Party, brief: Brief, limit: float) -> Position:
        gap, jump = brief.gap, brief.jump
        partial = review.PARTIAL in brief.options
        if not brief.payable:
            return Position(review.SET_ASIDE, (review.SET_ASIDE,),
                            "The instruments stay below the trigger, so no payment could be signed "
                            "whatever we decide. Set these reports aside and wait for the next batch.")
        if party.role == "municipality":
            return Position(review.APPROVE, (review.APPROVE,) + ((review.PARTIAL,) if partial else ()),
                            "Our teams are on the ground and these reports describe what they see. "
                            "Households are waiting, and aid that arrives late does not help them: "
                            "approve in full.")
        within = gap <= limit
        what = (f"Ground reports are {gap:g} points above the instruments" if gap else
                f"The reports would move a zone up {jump} tiers at once")
        if party.role == "coordinator":
            if partial and jump >= 2:
                return Position(review.PARTIAL, (review.PARTIAL, review.APPROVE if within else review.SET_ASIDE),
                                f"{what}. One tier now pays on what is already confirmed and leaves the "
                                "rest to the next review, when more reports are in. That is the step "
                                "every party can defend.")
            if within:
                return Position(review.APPROVE, (review.APPROVE,) + ((review.PARTIAL,) if partial else ()),
                                f"{what}, which is inside what the programme treats as a real difference "
                                "between instruments and the ground. The process was followed: approve.")
            return Position(review.SET_ASIDE, (review.SET_ASIDE,) + ((review.PARTIAL,) if partial else ()),
                            f"{what}. That is more than the programme can stand behind in an audit. Set "
                            "this batch aside; the next review takes every report again.")
        # A donor: its own money, its own limit.
        if within and jump < 2:
            return Position(review.APPROVE, (review.APPROVE,) + ((review.PARTIAL,) if partial else ()),
                            f"{what}. That is within the {limit:g} points our mandate accepts, and the "
                            "instruments themselves confirm damage. We release our share.")
        if partial and within:
            return Position(review.PARTIAL, (review.PARTIAL,),
                            f"{what}. We can pay one tier now on the evidence we have, and the rest once "
                            "a later review confirms it.")
        return Position(review.SET_ASIDE, (review.SET_ASIDE,),
                        f"{what}, beyond the {limit:g} points our mandate accepts. Money once paid is not "
                        "taken back, so we do not release it on this evidence.")


# ---------------------------------------------------------------- the debate
@dataclass
class Debate:
    brief: Brief
    messages: List[Message] = field(default_factory=list)
    recommended: Optional[str] = None  # the outcome the facilitator proposes, None if no agreement
    positions: Dict[str, Position] = field(default_factory=dict)  # each party's last position

    def transcript_hash(self) -> str:
        return transcript_hash(self.messages)


def transcript_hash(messages: Sequence[Any]) -> str:
    """Hash of the debate, written into the decision the parties sign: they sign knowing
    exactly which debate they read."""
    rows = [[m.performative, m.sender, m.content] if isinstance(m, Message)
            else [m["performative"], m["sender"], m["content"]] for m in messages]
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def tally(positions: Mapping[str, Position], options: Sequence[str]) -> Dict[str, List[str]]:
    """outcome -> the parties that could sign it."""
    return {o: sorted(name for name, p in positions.items() if o in p.accepts) for o in options}


def best(support: Mapping[str, List[str]], positions: Mapping[str, Position], quorum: int = 0) -> str:
    """Among the outcomes enough parties can sign, the one most parties prefer; then the one
    most can accept; then the more cautious. If none has enough yet, the one closest to it.

    Preference comes first on purpose. Parties are polite about what they "could live with",
    and counting that first would let one cautious party pull the council to its side against
    four who prefer otherwise: a veto by courtesy, which the quorum exists to rule out."""
    prefer = {o: sum(1 for p in positions.values() if p.prefers == o) for o in support}
    enough = [o for o in support if quorum and len(support[o]) >= quorum]
    if enough:
        return max(enough, key=lambda o: (prefer[o], len(support[o]), CAUTION[o]))
    return max(support, key=lambda o: (len(support[o]), prefer[o], CAUTION[o]))


def run(brief: Brief, parties: Sequence[Party], quorum: int, rounds: int, voice: Voice,
        fallback: Optional[Voice] = None) -> Debate:
    """Run the debate to its recommendation. Never raises because a voice failed: a party whose
    agent cannot speak falls back to its scripted mandate, and the record says so."""
    fallback = fallback or ScriptedVoice()
    debate = Debate(brief)
    d = brief.disaster_id

    def say(party: Party, round_no: int, proposal: Optional[str]) -> Position:
        try:
            position = checked(voice.speak(party, brief, list(debate.messages), proposal), brief)
        except Exception as exc:  # a model that is down, slow or off the script
            scripted = checked(fallback.speak(party, brief, list(debate.messages), proposal), brief)
            position = Position(scripted.prefers, scripted.accepts, scripted.argument,
                                f"scripted (the model did not answer: {type(exc).__name__})")
        debate.positions[party.name] = position
        if proposal is None:
            debate.messages.append(Message(d, "INFORM", party.name, {
                "kind": "position", "round": round_no, "role": party.role, **asdict(position)}))
        else:
            agrees = proposal in position.accepts
            debate.messages.append(Message(d, "ACCEPT" if agrees else "REJECT", party.name, {
                "kind": "reply", "round": round_no, "role": party.role, "to": proposal, **asdict(position)}))
        return position

    # The debate opens with the brief itself, so the record shows what every agent was given.
    debate.messages.append(Message(d, "INFORM", FACILITATOR, {
        "kind": "brief", "round": 0, "text": brief.text(), "options": list(brief.options),
        "digest": brief.digest, "revision": brief.revision}))
    proposal: Optional[str] = None
    for round_no in range(1, rounds + 1):
        for party in parties:
            say(party, round_no, proposal)
        support = tally(debate.positions, brief.options)
        choice = best(support, debate.positions, quorum)
        agreed = len(support[choice]) >= quorum
        against = sorted(set(debate.positions) - set(support[choice]))
        first = sorted(name for name, p in debate.positions.items() if p.prefers == choice)
        last = round_no == rounds
        if agreed:
            summary = (f"{len(support[choice])} of {len(parties)} parties can sign \"{LABEL[choice]}\" "
                       f"({', '.join(support[choice])}), and it is the first choice of {len(first)}."
                       + (f" Not in agreement: {', '.join(against)}; their reasons stay on the record."
                          if against else " Nobody objects.")
                       + f" I recommend it. It takes effect only when {quorum} parties sign.")
        elif last:
            summary = (f"No outcome has the {quorum} parties it needs: "
                       + "; ".join(f"{LABEL[o]}: {len(s)}" for o, s in support.items())
                       + ". I make no recommendation. The hold stays until "
                       f"{quorum} parties sign the same outcome, or the disaster closes.")
        else:
            summary = (f"No outcome has the {quorum} parties it needs yet. \"{LABEL[choice]}\" is closest "
                       f"with {len(support[choice])} ({', '.join(support[choice]) or 'nobody'}). I put it "
                       "to everyone: having heard the others, can your party accept it?")
        debate.messages.append(Message(d, "PROPOSE", FACILITATOR, {
            "kind": "proposal", "round": round_no, "outcome": choice if agreed or not last else None,
            "final": agreed or last, "support": support, "summary": summary}))
        if agreed:
            debate.recommended = choice
            break
        proposal = choice
    return debate

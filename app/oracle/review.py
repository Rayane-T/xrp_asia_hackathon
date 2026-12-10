"""Review cycle: what happens to an attested disaster when ground reports keep arriving.

Instruments publish in minutes; field reports arrive over hours and days. So after the
first attestation the committee reviews the disaster at a fixed rhythm, each time with
every report received so far, and each review ends in exactly one of three decisions:

  no_change  the usual case. No zone crosses into a higher tier. Signed and put on the
             ledger so the chain of reviews is complete, but it moves no money.
  top_up     at least one zone crosses into a higher tier. Households there receive the
             difference between the new level and what this disaster already gave them.
  hold       the evidence is too surprising to act on automatically: ground reports
             are above the instruments by more than `hold_gap` points, or a zone
             would jump `hold_tier_jump` tiers at once. Nothing is signed. The hold
             goes to a council of the parties concerned (see council.py): their agents
             debate, then the parties sign one of three outcomes on the ledger, and
             the review runs again under that decision:
               approve    act on the reports in full;
               partial    act on them, but no zone climbs more than one tier now;
               set_aside  these reports are not acted on.

Aid already granted is never taken back, so a cycle can only push payments up. That is
why it has limits an attacker with exaggerated reports cannot talk their way around:
a fixed rhythm (the agents refuse a review that comes too soon), a closing date and a
maximum number of reviews, payment only on a tier change, the per-household cap and
the donor's remaining budget.

One exception to the rhythm, `oracle.review.early_rise`: a typhoon can strengthen within the
hour, long before anyone can report from the ground. So the first review of a disaster whose
hazard has an official source may come sooner than the rhythm when it is made from the two
instruments only, no ground report, and then it can only raise a zone by `max_tiers`. The
fused score must reach the higher tier and each instrument must itself stand at `each_signal`:
`trigger` (it still supports a payout) or `tier` (it reaches the higher tier by itself). It
happens once per disaster; every later review follows the rhythm. Ground reports, the part
a person can exaggerate, get no such exception.

`decide` is a pure function. The proposer runs it to make a proposal, and every
agent runs it again on the same inputs before signing: nobody takes the decision on
trust.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Tuple

from app.oracle import fusion
from app.rules.engine import tier_for

NO_CHANGE, TOP_UP, HOLD = "no_change", "top_up", "hold"
INSTRUMENTS = ("primary", "confirm")
APPROVE, PARTIAL, SET_ASIDE = "approve", "partial", "set_aside"  # what the council can decide on a hold
LIFTS = (APPROVE, PARTIAL)  # the two decisions under which a held review runs again


@dataclass(frozen=True)
class Decision:
    outcome: str  # no_change | top_up | hold
    scores: Dict[str, float]  # the scores in force after this review (unchanged on hold)
    raised: Dict[str, Tuple[int, int]]  # zone -> (tier before, tier after), only for zones that go up
    reason: str


def readings_digest(readings: Mapping[str, Mapping[str, float]]) -> str:
    """What a council decision is bound to: exactly these readings, nothing else."""
    canonical = {role: {zone: float(v) for zone, v in sorted(values.items())}
                 for role, values in sorted(readings.items())}
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def tier_ceiling(tier: int, rules: Mapping) -> float:
    """The highest score still inside a tier, in the ledger's precision (tenths of a point)."""
    above = sorted(float(row["min"]) for row in rules["tiers"] if int(row["tier"]) > tier)
    return round(above[0] - 0.1, 1) if above else 100.0


def tier_floor(tier: int, rules: Mapping) -> float:
    """The lowest score of a tier."""
    return min(float(row["min"]) for row in rules["tiers"] if int(row["tier"]) == tier)


def early_rise(rules: Mapping) -> Optional[Mapping]:
    """The published exception to the rhythm, or None when the rules have none."""
    return rules["oracle"]["review"].get("early_rise") or None


def is_early(revision: int, previous_at: int, now: int, readings: Mapping[str, Mapping[str, float]],
             hazard: str, rules: Mapping) -> bool:
    """Is this the one review that may come sooner than the rhythm: the first review of a
    disaster with an official source, made from the two instruments and nothing else."""
    return bool(early_rise(rules) and revision == 2 and wait_seconds(previous_at, now, rules) > 0
                and rules.get("hazards", {}).get(hazard, {}).get("official")
                and set(readings) == set(INSTRUMENTS))


def decide_early(previous: Mapping[str, float], readings: Mapping[str, Mapping[str, float]],
                 weights: Mapping[str, float], rules: Mapping) -> Decision:
    """The early review: only a rise both instruments stand behind, never more than `max_tiers`.
    It holds nothing for the council: without ground reports and with that limit there is no
    surprise to put to it. A zone that does not qualify simply stays where it is."""
    cfg = early_rise(rules)
    if cfg is None:
        raise ValueError("these rules allow no early review")
    limit, each = int(cfg["max_tiers"]), str(cfg.get("each_signal", "trigger"))
    if each not in ("trigger", "tier"):
        raise ValueError("early_rise.each_signal is trigger or tier")
    scores = {zone: float(score) for zone, score in previous.items()}
    raised: Dict[str, Tuple[int, int]] = {}
    for zone in sorted(previous):   # an early review adds no zone: that is a first attestation's job
        sub = {role: readings.get(role, {}).get(zone) for role in INSTRUMENTS}
        if any(value is None for value in sub.values()):
            continue
        fused = fusion.fuse({**sub, "reports": None}, weights, exclude_outliers=True)
        if fused is None:
            continue
        before = tier_for(previous[zone], rules)[0]
        after = tier_for(fused, rules)[0]
        if after <= before:
            continue
        if after - before > limit:
            after = before + limit
            fused = tier_ceiling(after, rules)
        needed = tier_floor(after, rules) if each == "tier" else float(fusion.TRIGGER)
        if any(value < needed for value in sub.values()):
            continue
        raised[zone] = (before, after)
        scores[zone] = fused
    if raised:
        detail = ", ".join(f"{zone} tier {a} to {b}" for zone, (a, b) in sorted(raised.items()))
        return Decision(TOP_UP, scores, raised, f"higher tier measured by both instruments, ahead of the rhythm: {detail}")
    return Decision(NO_CHANGE, scores, {}, "no zone crosses into a higher tier on both instruments")


EARLY_NEEDS_A_RISE = "an early review is only for a rise both instruments stand behind"


def decide(previous: Mapping[str, float], readings: Mapping[str, Mapping[str, float]],
           weights: Mapping[str, float], rules: Mapping, approved: object = False) -> Decision:
    """previous: zone -> score in force. readings: role -> {zone: sub-score}, all reports so far.

    approved: '' or False for an ordinary review; 'approve' (or True) when the council lifted the
    hold in full; 'partial' when it lifted it with the limit of one tier per zone for now.
    """
    cfg = rules["oracle"]["review"]
    mode = APPROVE if approved is True else str(approved or "")
    if mode not in ("", *LIFTS):
        raise ValueError(f"a review runs under no decision, approve or partial, not {mode}")
    approved = bool(mode)
    jump = int(cfg["hold_tier_jump"])
    zones = set(previous)
    for values in readings.values():
        zones.update(values)
    scores = {zone: float(score) for zone, score in previous.items()}
    raised: Dict[str, Tuple[int, int]] = {}
    holds = []
    for zone in sorted(zones):
        sub = {role: readings.get(role, {}).get(zone) for role in fusion.ROLES}
        instruments = [sub[r] for r in ("primary", "confirm") if sub[r] is not None]
        reports: Optional[float] = sub["reports"]
        if reports is not None and instruments and not approved:
            measured = sum(instruments) / len(instruments)
            # Only a surprise upwards can raise a payment, so only that one needs a person.
            if reports - measured > float(cfg["hold_gap"]):
                holds.append(f"{zone}: ground reports say {reports:g}, instruments say {measured:g}")
                continue
        fused = fusion.fuse(sub, weights, exclude_outliers=not approved)
        if fused is None:
            continue
        before = tier_for(previous.get(zone, 0), rules)[0]
        after = tier_for(fused, rules)[0]
        if after <= before:
            continue  # small movements, and any movement down, change nothing
        if after - before >= jump and not approved:
            holds.append(f"{zone}: would jump from tier {before} to tier {after} in one review")
            continue
        if after - before >= jump and mode == PARTIAL:
            # The council's limit: the largest climb that needs no hold, at the top of that tier.
            # The rest can follow at a later review, if the evidence still stands.
            after = before + jump - 1
            fused = tier_ceiling(after, rules)
        raised[zone] = (before, after)
        scores[zone] = fused
    if holds:
        return Decision(HOLD, {z: float(s) for z, s in previous.items()}, {}, "; ".join(holds))
    if raised:
        detail = ", ".join(f"{zone} tier {a} to {b}" for zone, (a, b) in sorted(raised.items()))
        return Decision(TOP_UP, scores, raised, f"higher tier confirmed: {detail}")
    return Decision(NO_CHANGE, scores, {}, "no zone crosses into a higher tier")


def seconds(setting: Mapping, rules: Mapping) -> int:
    """A duration from rules.yaml, in demo seconds or in real hours or days."""
    if rules.get("demo_time_scale"):
        return int(setting["demo_seconds"])
    return int(setting.get("real_hours", 0)) * 3600 + int(setting.get("real_days", 0)) * 86400


def wait_seconds(previous_at: int, now: int, rules: Mapping) -> int:
    """Seconds until the fixed rhythm allows the next review, 0 if it may take place now."""
    return max(seconds(rules["oracle"]["review"]["every"], rules) - (now - previous_at), 0)


def timing_problem(revision: int, previous_at: int, started_at: int, now: int, rules: Mapping,
                   early: bool = False) -> str:
    """Why a review may not take place now, or ''. Times are ledger times (Ripple epoch seconds).
    early: this is the one review `is_early` allows ahead of the rhythm."""
    cfg = rules["oracle"]["review"]
    if revision - 1 > int(cfg["max_reviews"]):
        return f"this disaster already had its {cfg['max_reviews']} reviews"
    if now - started_at > seconds(cfg["close_after"], rules):
        return "this disaster is closed: its review period has ended"
    wait = seconds(cfg["every"], rules) - (now - previous_at)
    if wait > 0 and not early:
        return f"too soon: reviews follow a fixed rhythm, the next one is due in {wait} s"
    return ""

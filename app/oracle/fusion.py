"""Fusion of three independent readings into one score per zone. Pure functions.

Each agent turns its own source into a 0-100 sub-score per zone. The zone score is
the weighted mean of the sub-scores that are available. A missing reading is an
abstention, never a zero.
"""
from __future__ import annotations

from typing import Dict, Mapping, Optional

ROLES = ("primary", "confirm", "reports")
TRIGGER = 40  # lowest score that pays out (tier 1); an agent signs only above it
LEDGER_SCALE = 1  # scores go on the ledger in tenths of a point


def ledger_units(score: float) -> int:
    return int(round(score * 10 ** LEDGER_SCALE))


def measure_subscore(hazard: str, value: float, rules: Mapping) -> float:
    """Sub-score for a physical measurement (mm of rain, m/s of wind, degrees WBGT).

    The hazard's `scale` in rules.yaml is a list of (measure, sub-score) points. Below the
    first point the sub-score is 0, above the last it is the last score, linear in between.
    """
    scale = rules["hazards"][hazard]["scale"]
    value = float(value)
    if value < scale[0][0]:
        return 0.0
    for (x0, y0), (x1, y1) in zip(scale, scale[1:]):
        if value <= x1:
            return round(y0 + (y1 - y0) * (value - x0) / (x1 - x0), 1)
    return float(scale[-1][1])


def level_subscore(hazard: str, key: str, rules: Mapping) -> float:
    """Sub-score for one of the hazard's named levels. An unknown level scores 0."""
    for level in rules["hazards"][hazard]["levels"]:
        if str(level["key"]) == str(key):
            if "score" in level:
                return float(level["score"])
            return measure_subscore(hazard, level["value"], rules)
    return 0.0


OUTLIER_TOLERANCE = 30.0  # a source this far from the others is set aside, not averaged in


def fuse(subscores: Mapping[str, Optional[float]], weights: Mapping[str, float],
         exclude_outliers: bool = True) -> Optional[float]:
    """Weighted mean of the sources that agree with each other. None if there is no agreement.

    - A source that did not report is an abstention, never a zero.
    - One source alone never produces a score.
    - `exclude_outliers=False` is used only for a review the hold council has approved.
    - With three sources, one that is further than OUTLIER_TOLERANCE from the median is
      set aside: a broken sensor must not drag the score down, and a lone alarmist must
      not push it up. With two sources that far apart, there is no score at all.
    """
    present = {r: float(s) for r, s in subscores.items() if s is not None}
    if len(present) < 2:
        return None
    values = sorted(present.values())
    if not exclude_outliers:
        pass  # a person has looked at the disagreement and said the readings stand: plain weighted mean
    elif len(values) == 2:
        if values[1] - values[0] > OUTLIER_TOLERANCE:
            return None  # the two sources disagree: abstain
    else:
        median = values[len(values) // 2]
        present = {r: s for r, s in present.items() if abs(s - median) <= OUTLIER_TOLERANCE}
        if len(present) < 2:
            return None
    total_weight = sum(weights[r] for r in present)
    return round(sum(weights[r] * s for r, s in present.items()) / total_weight, 2)


def zone_scores(
    readings: Mapping[str, Mapping[str, float]], weights: Mapping[str, float]
) -> Dict[str, float]:
    """readings: role -> {zone: sub-score}. Returns zone -> fused score."""
    zones = set()
    for per_zone in readings.values():
        zones.update(per_zone)
    out = {}
    for zone in sorted(zones):
        score = fuse({role: readings.get(role, {}).get(zone) for role in ROLES}, weights)
        if score is not None:
            out[zone] = score
    return out

"""Simulation mode: fixture readings for the three agents. Everything downstream is real."""
from __future__ import annotations

import random
from typing import Dict, Mapping, Optional

from app.oracle import fusion

SCENARIOS = {
    "silent_source": "First hours: the two instrument sources decide, ground reports are not in yet",
    "normal": "The three sources agree, each with its own measurement noise",
    "faulty_sensor": "The confirmation source reads almost nothing: it must refuse, the other two decide",
    "lone_alarm": "Only the reports source sees damage: one agent alone must not trigger a payout",
}


def event(hazard: str, zone_level: Mapping[str, str], rules: Mapping, drop_agent: str = "",
          scenario: str = "normal", seed: Optional[str] = None) -> Dict[str, Dict[str, float]]:
    """zone_level: zone -> one of the hazard's level keys in rules.yaml.

    Each source gets its own independent noise (seeded, so a run can be replayed).
    `drop_agent` silences one role. `scenario` injects a fault, see SCENARIOS.
    """
    truth = {z: fusion.level_subscore(hazard, level, rules) for z, level in zone_level.items()}
    return _readings(truth, drop_agent, scenario, seed)


def typhoon(zone_wind: Mapping[str, str], rules: Mapping, drop_agent: str = "",
            scenario: str = "normal", seed: Optional[str] = None) -> Dict[str, Dict[str, float]]:
    """zone_wind: zone -> maximum sustained wind in m/s, one of the typhoon's levels ('29' to '54')."""
    return event("typhoon", zone_wind, rules, drop_agent, scenario, seed)


def _readings(truth: Mapping[str, float], drop_agent: str, scenario: str,
              seed: Optional[str]) -> Dict[str, Dict[str, float]]:
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}")
    rng = random.Random(seed)
    spread = {"primary": 0.0, "confirm": 4.0, "reports": 7.0}  # reports are the noisiest source
    readings = {
        role: {z: round(min(max(v + rng.uniform(-s, s), 0), 100), 1) for z, v in truth.items()}
        for role, s in spread.items()
    }
    if scenario == "silent_source":
        readings.pop("reports")
    elif scenario == "faulty_sensor":
        readings["confirm"] = {z: round(rng.uniform(0, 8), 1) for z in truth}
    elif scenario == "lone_alarm":
        readings["primary"] = {z: round(rng.uniform(0, 10), 1) for z in truth}
        readings["confirm"] = {z: round(rng.uniform(0, 10), 1) for z in truth}
        readings["reports"] = {z: 100.0 for z in truth}
    if drop_agent:
        readings.pop(drop_agent, None)
    return readings


GROUND_REPORTS = {  # a new batch of field reports, compared with what the instruments measured
    "confirm": ("New reports confirm the instruments", 0.0),
    "worse": ("New reports: damage worse than measured", 28.0),
    # A sudden flood of alarming reports, four times everything received before: the pattern a
    # hold exists for. It may be a real second blow (the surge after the wind), or someone trying to push payments up.
    "far_worse": ("A flood of new reports: far worse than measured (held for the council)", 60.0),
    "lighter": ("New reports: damage lighter than measured", -25.0),
}


FLOOD = 4  # a flood outweighs all earlier batches together by this much


def review_readings(instruments: Mapping[str, Mapping[str, float]], earlier_reports: Optional[Mapping[str, float]],
                    batches: int, kind: str) -> Dict[str, Dict[str, float]]:
    """Readings for a review: the instruments republish what they measured, and the reports
    source publishes the average of every batch of field reports received so far.

    earlier_reports is that average before this batch, made of `batches` batches.
    """
    shift = GROUND_REPORTS[kind][1]
    readings = {role: dict(values) for role, values in instruments.items() if role in ("primary", "confirm")}
    zones = sorted({zone for values in readings.values() for zone in values})
    reports = {}
    for zone in zones:
        measured = [values[zone] for values in readings.values() if zone in values]
        batch = min(max(sum(measured) / len(measured) + shift, 0), 100)
        before = (earlier_reports or {}).get(zone)
        if before is None or batches < 1:
            reports[zone] = round(batch, 1)
        elif kind == "far_worse":
            reports[zone] = round((before + FLOOD * batch) / (1 + FLOOD), 1)
        else:
            reports[zone] = round((before * batches + batch) / (batches + 1), 1)
    readings["reports"] = reports
    return readings

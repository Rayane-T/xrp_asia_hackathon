"""Rules engine: a pure function from (household, zone score, rules) to allocations.

No ledger, no database, no clock: everything it needs is passed in, so anyone can
recompute an amount from public inputs (the on-chain zone score and the rules file
whose SHA-256 hash is written into the attestation).
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import yaml

CENT = Decimal("0.01")


@dataclass(frozen=True)
class Household:
    household_hash: str  # salted hash; the only household identifier that leaves the database
    zone_code: str  # for example JP-17-201
    members: int
    category: str  # elderly | child | disabled | none
    prior_disasters: int = 0


@dataclass(frozen=True)
class Allocation:
    layer: str  # NATIONAL | PREFECTURE | NGO
    account: str  # keystore name of the donor layer account
    amount: Decimal
    cancel_after: int  # Ripple epoch seconds
    tier: int
    use: tuple


def load_rules(path: str | Path) -> Dict[str, Any]:
    # safe_load: the rules file can never execute code.
    return yaml.safe_load(Path(path).read_text())


def rules_hash(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tier_for(score: float, rules: Mapping[str, Any]) -> tuple[int, Decimal]:
    """Highest tier whose minimum the score reaches. (0, 0) means no payout."""
    best = (0, Decimal(0))
    for row in sorted(rules["tiers"], key=lambda r: r["min"]):
        if score >= row["min"]:
            best = (int(row["tier"]), Decimal(str(row["multiplier"])))
    return best


def household_factor(members: int, rules: Mapping[str, Any]) -> Decimal:
    cfg = rules["household_factor"]
    factor = Decimal(1) + Decimal(str(cfg["per_extra_member"])) * max(members - 1, 0)
    return min(factor, Decimal(str(cfg["max_factor"])))


def _where_ok(where: Mapping[str, Any], zone_code: str) -> bool:
    if where.get("any"):
        return True
    if "prefecture" in where:
        return zone_code == where["prefecture"] or zone_code.startswith(where["prefecture"] + "-")
    if "country" in where:
        return zone_code == where["country"] or zone_code.startswith(where["country"] + "-")
    return False  # unknown condition: deny by default


def _who_ok(who: Mapping[str, Any], category: str) -> bool:
    categories = who.get("categories")
    if categories == "any":
        return True
    return isinstance(categories, list) and category in categories


def allocate(
    household: Household,
    zone_score: float,
    rules: Mapping[str, Any],
    now: int,
    already_allocated: Optional[Mapping[str, Decimal]] = None,
) -> List[Allocation]:
    """One allocation per donor layer whose conditions the household meets.

    `now` is the ledger close time (Ripple epoch). `already_allocated` maps a layer
    to what this household already received from it in the same programme, so the
    household cap holds across tranches and overlapping disasters.
    """
    if household.members < 1:
        raise ValueError("a household has at least one member")
    already = already_allocated or {}
    tier, multiplier = tier_for(zone_score, rules)
    if tier == 0:
        return []
    factor = household_factor(household.members, rules)
    topup = Decimal(1) + (Decimal(str(rules["repeat_topup"])) if household.prior_disasters >= 1 else 0)
    demo = bool(rules.get("demo_time_scale"))

    out: List[Allocation] = []
    for layer, cfg in rules["donors"].items():
        if tier < int(cfg["min_tier"]):
            continue
        if not _where_ok(cfg["where"], household.zone_code):
            continue
        if not _who_ok(cfg["who"], household.category):
            continue
        wanted = Decimal(str(cfg["base_grant"])) * multiplier * factor * topup
        room = Decimal(str(cfg["household_cap"])) - Decimal(already.get(layer, 0))
        amount = min(wanted, room).quantize(CENT, rounding=ROUND_DOWN)
        if amount <= 0:
            continue
        window = cfg["window"]
        seconds = int(window["demo_seconds"]) if demo else int(window["real_days"]) * 86400
        out.append(
            Allocation(
                layer=layer,
                account=cfg["account"],
                amount=amount,
                cancel_after=now + seconds,
                tier=tier,
                use=tuple(cfg.get("use", [])),
            )
        )
    return out

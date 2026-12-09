"""Instrument data: the one place where an outside data provider plugs in.

The only provider planned is wellbian. Its API is not available yet, so nothing here calls it and
nothing here guesses its format. Until it is wired in, the readings come from
app/oracle/simulate.py (fixtures), and every disaster is marked simulated on the ledger.

What the rest of the system expects from this module, whatever the provider returns:

    {"primary": {zone: sub-score}, "confirm": {zone: sub-score}}

with zones as in the registry (for example "JP-17-204") and sub-scores from 0 to 100. A measure is
turned into a sub-score with app.oracle.fusion.measure_subscore or level_subscore, on the scales
of rules.yaml. A role with no data is left out (an abstention), never given a zero. That mapping
is what attest.attest() takes as `readings`; the third role, "reports", comes from the field agents.
"""
from __future__ import annotations

import os
from typing import Dict, Iterable, Mapping

PROVIDER = "wellbian"


class SourceNotReady(RuntimeError):
    """The provider is not configured or not wired in yet."""


def configured() -> bool:
    return bool(os.environ.get("WELLBIAN_API_URL") and os.environ.get("WELLBIAN_API_KEY"))


def instrument_readings(hazard: str, zones: Iterable[str], rules: Mapping) -> Dict[str, Dict[str, float]]:
    """Readings of the two instrument roles for these zones. To write when the API is known."""
    if not configured():
        raise SourceNotReady("wellbian is not configured: set WELLBIAN_API_URL and WELLBIAN_API_KEY in .env")
    raise SourceNotReady("the wellbian client is not written yet: its API was not available at the time of writing")

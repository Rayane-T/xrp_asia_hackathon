"""Instrument data: the one place where an outside data provider plugs in.

The only provider is wellbian (Wellbian Labs, "Weather Data Market", https://weathermarket.io/docs).
It serves weather for a catalogue of cities, each tied to one airport station. Its cities are
not the registry's zones, so only what rules.yaml declares can be read:

    hazards.<hazard>.instrument     which measure answers this hazard: wind (typhoon) or wbgt
                                    (heatwave). A hazard without it (flood) cannot be read.
    oracle.instruments.zones        zone -> {city, station}: the catalogue city and the ICAO
                                    station that stand for a zone. A zone left out is not read.
                                    Several zones can share a city: the wards on Osaka Bay are
                                    all read as Osaka, station RJBB (Kansai International).

The two instrument roles read two different products of the provider:

    primary   the consensus of the provider's feeds for the city, right now
              (/api/v1/index free, /api/v1/sub/live with a subscription token,
              /api/v1/agent/oracle with a metered key)
    confirm   the airport station's own record of the current local day
              (/api/v1/station/{icao}/{date}): extremes over its METAR observations

They are not independent: the station's observations are one of the feeds behind the consensus.
The confirm role checks the consensus against the raw measurement of one named instrument.

What the rest of the system expects from this module:

    {"primary": {zone: sub-score}, "confirm": {zone: sub-score}}

with sub-scores from 0 to 100 on the scales of rules.yaml. A zone the provider has nothing for
is left out (an abstention), never given a zero. That mapping is what attest.attest() takes as
`readings`; the third role, "reports", comes from the field agents.
"""
from __future__ import annotations

import math
import os
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

import httpx

from app import config  # noqa: F401  (reads .env, so the settings below are there outside the web app too)
from app.oracle import fusion

PROVIDER = "wellbian"
ATTRIBUTION = ("Powered by Weather Data Market", "https://weathermarket.io")  # the licence asks for this credit
TIMEOUT = 10.0
MEASURES = ("wind", "wbgt")

Readings = Dict[str, Dict[str, float]]


class SourceNotReady(RuntimeError):
    """The provider is not configured, does not cover what was asked, or did not answer."""


def configured() -> bool:
    """The address is enough: the consensus and the station records have a free tier."""
    return bool(os.environ.get("WELLBIAN_API_URL"))


def measure_of(hazard: str, rules: Mapping[str, Any]) -> str:
    """The measure rules.yaml reads for this hazard, or '' when wellbian cannot answer it."""
    measure = str(rules["hazards"].get(hazard, {}).get("instrument", ""))
    return measure if measure in MEASURES else ""


def coverage(rules: Mapping[str, Any]) -> Dict[str, Dict[str, str]]:
    """zone -> {'city', 'station'} for the zones wellbian stands for."""
    zones = rules.get("oracle", {}).get("instruments", {}).get("zones", {}) or {}
    return {str(zone): {"city": str(place["city"]), "station": str(place["station"])}
            for zone, place in zones.items()}


def wbgt(temperature: float, humidity: float) -> float:
    """Estimate of the wet-bulb globe temperature from air temperature (degrees C) and relative
    humidity (%). The provider publishes no WBGT; this is the simplified formula of the Australian
    Bureau of Meteorology, which assumes moderate sun and light wind instead of measuring them."""
    pressure = humidity / 100 * 6.105 * math.exp(17.27 * temperature / (237.7 + temperature))
    return round(0.567 * temperature + 0.393 * pressure + 3.94, 1)


def _consensus_call() -> Tuple[str, Dict[str, str]]:
    """Path and header for the consensus, chosen by the credential's prefix."""
    key = os.environ.get("WELLBIAN_API_KEY", "")
    if key.startswith("wdm_sub_"):
        return "/api/v1/sub/live", {"Authorization": f"Bearer {key}"}
    if key.startswith("wdm_key_"):
        return "/api/v1/agent/oracle", {"x-api-key": key}
    if key:
        raise SourceNotReady("WELLBIAN_API_KEY is neither a subscription token (wdm_sub_) nor a metered key (wdm_key_)")
    return "/api/v1/index", {}


def _get(client: httpx.Client, path: str, params: Optional[Mapping[str, str]] = None,
         headers: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    try:
        response = client.get(path, params=params, headers=headers)
    except httpx.HTTPError as exc:
        raise SourceNotReady(f"wellbian did not answer ({type(exc).__name__})") from None
    if response.status_code != 200:
        why = {401: "refused the credential", 402: "asks for payment: the credits are spent or the city is not subscribed",
               429: "free tier used up for this hour"}.get(response.status_code, "answered with an error")
        raise SourceNotReady(f"wellbian {why} (HTTP {response.status_code} on {path})")
    try:
        body = response.json()
    except ValueError:
        raise SourceNotReady(f"wellbian's answer on {path} is not JSON") from None
    if not isinstance(body, dict):
        raise SourceNotReady(f"wellbian's answer on {path} is not an object")
    return body


def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _consensus_row(body: Mapping[str, Any], city: str) -> Mapping[str, Any]:
    """The part of a consensus answer that is about this city: its row in `cities` (/index), or
    the answer itself (/sub/live and /agent/oracle name one city and carry the index directly)."""
    rows = [r for r in body.get("cities") or [] if isinstance(r, dict) and r.get("city") == city]
    return rows[0] if rows else body


def _consensus_value(body: Mapping[str, Any], city: str, measure: str) -> Optional[float]:
    """The measure from a consensus answer. Names as served: /index gives index.temp, index.humi,
    index.wind; /sub/live puts the same three one level down, under index.values. A consensus
    the provider itself does not call verified is not read: the role abstains."""
    row = _consensus_row(body, city)
    verdict = row.get("verdict") or (row.get("verdictOracle") or {}).get("verdict")
    if isinstance(verdict, str) and verdict != "verified":
        return None
    index = row.get("index")
    if isinstance(index, dict) and isinstance(index.get("values"), dict):
        index = index["values"]
    if not isinstance(index, dict):
        return None
    if measure == "wind":
        return _number(index.get("wind"))
    temperature, humidity = _number(index.get("temp")), _number(index.get("humi"))
    return None if temperature is None or humidity is None else wbgt(temperature, humidity)


def _consensus_run(body: Mapping[str, Any], city: str) -> str:
    """Which run of the consensus a reading came from: its id and time, for the signed basis."""
    index = _consensus_row(body, city).get("index")
    run = body.get("runId") or (index.get("runId") if isinstance(index, dict) else "") or ""
    return f"{city} {run} {body.get('asOf', '')}".strip()


def _station_value(record: Mapping[str, Any], measure: str) -> Optional[float]:
    """The measure from a station's day record: the strongest wind, or the WBGT estimate at the
    day's highest temperature with its mean humidity. Field names as served, under `values`."""
    values = record.get("values")
    if not isinstance(values, dict):
        return None
    if measure == "wind":
        return _number(values.get("windMax"))
    temperature, humidity = _number(values.get("tmax")), _number(values.get("humidityMean"))
    return None if temperature is None or humidity is None else wbgt(temperature, humidity)


def instrument_evidence(hazard: str, zones: Iterable[str], rules: Mapping[str, Any],
                        client: Optional[httpx.Client] = None) -> Tuple[Readings, Dict[str, Dict[str, Any]]]:
    """Read wellbian now for these zones. Returns (readings, basis): the sub-scores of the two
    instrument roles, and for each role what its reading was made from, to be signed with it."""
    if not configured():
        raise SourceNotReady("wellbian is not configured: set WELLBIAN_API_URL in .env")
    measure = measure_of(hazard, rules)
    if not measure:
        raise SourceNotReady(f"wellbian has no measure for the hazard {hazard}")
    places = coverage(rules)
    asked = sorted(set(zones))
    covered = [z for z in asked if z in places]
    if not covered:
        raise SourceNotReady("wellbian covers none of these zones")
    path, headers = _consensus_call()
    own = client is None
    client = client or httpx.Client(base_url=os.environ["WELLBIAN_API_URL"].rstrip("/"), timeout=TIMEOUT)
    readings: Readings = {"primary": {}, "confirm": {}}
    basis: Dict[str, Dict[str, Any]] = {
        "primary": {"provider": PROVIDER, "product": "consensus", "measure": measure, "values": {}, "runs": {}},
        "confirm": {"provider": PROVIDER, "product": "station record", "measure": measure, "values": {}, "records": {}}}
    consensus_of: Dict[str, Dict[str, Any]] = {}             # one call per city and per station,
    record_of: Dict[str, Tuple[str, Dict[str, Any]]] = {}    # however many zones they stand for
    try:
        for zone in covered:
            city, station = places[zone]["city"], places[zone]["station"]
            if city not in consensus_of:
                consensus_of[city] = _get(client, path, {"city": city}, headers)
            consensus = consensus_of[city]
            value = _consensus_value(consensus, city, measure)
            if value is not None:
                readings["primary"][zone] = fusion.measure_subscore(hazard, value, rules)
                basis["primary"]["values"][zone] = value
                basis["primary"]["runs"][zone] = _consensus_run(consensus, city)
            if station not in record_of:
                today = _get(client, f"/api/v1/station/{station}").get("stationToday")
                record_of[station] = ((today, _get(client, f"/api/v1/station/{station}/{today}"))
                                      if isinstance(today, str) and today else ("", {}))
            today, record = record_of[station]
            if today:
                value = _station_value(record, measure)
                if value is not None:
                    readings["confirm"][zone] = fusion.measure_subscore(hazard, value, rules)
                    basis["confirm"]["values"][zone] = value
                    basis["confirm"]["records"][zone] = f"{station} {today} {record.get('revision', '')}".strip()
    finally:
        if own:
            client.close()
    readings = {role: values for role, values in readings.items() if values}
    return readings, {role: basis[role] for role in readings}


def instrument_readings(hazard: str, zones: Iterable[str], rules: Mapping[str, Any],
                        client: Optional[httpx.Client] = None) -> Readings:
    """Readings of the two instrument roles for these zones."""
    return instrument_evidence(hazard, zones, rules, client)[0]

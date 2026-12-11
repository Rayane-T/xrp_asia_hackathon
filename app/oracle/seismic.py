"""An earthquake, read from two agencies that do not depend on each other.

wellbian measures weather and has nothing for an earthquake, so this hazard has its own two
sources, each read by its own agent, as for the typhoon:

    primary   the seismic intensity the Japan Meteorological Agency observed in the ward itself
              (shindo, from the seismometers of the municipality). This is a measurement on the
              spot, published per municipality within minutes of the earthquake. A ward the
              agency lists in no recent earthquake reads as 0. An agency that does not answer
              is an abstention.
    confirm   the United States Geological Survey's catalogue: did an agency on another
              continent, with its own network, locate the same earthquake (about the same time,
              about the same place)? The USGS gives no intensity per ward. When it has the
              earthquake it confirms the intensity observed; when it does not it reads 0, which
              contradicts the first agent and stops the payout. This is what a forged or broken
              feed of one agency cannot pass.

An agent signs only where its own source reaches the trigger (app/oracle/agents.py), so the two
together are an AND. Declared in rules.yaml:

    hazards.earthquake.instrument: shindo
    oracle.seismic.max_age_minutes     an earthquake older than this is not read
    oracle.seismic.official            country -> agency (only JP: jma)
    oracle.seismic.usgs                min_magnitude, match_km, match_seconds, quiet_km

A zone is matched to the agency's municipality code: JP-27-104 is 2710400 (the prefecture, the
municipality, then 00), unless oracle.seismic.codes names another.

Formats. Both were read on 11 December 2026, on the earthquake of 19 November 2026 in Kumamoto
(JMA: magnitude 5.7, intensity 5 lower; USGS: us7000tz1n, magnitude 5.3, 6 km away, the same
minute). tests/test_seismic.py keeps those two answers as they were served.
    JMA    https://www.jma.go.jp/bosai/quake/data/list.json : a list of reports; a report of
           hypocentre and intensity carries `eid`, `at` (origin time), `cod` (ISO 6709 position),
           `mag`, and `int`: prefectures, each with `city`: [{code, maxi}]. maxi is the
           intensity class: 1 to 4, 5-, 5+, 6-, 6+, 7.
    USGS   https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson : GeoJSON features
           with properties.mag, properties.time (ms) and geometry.coordinates [lon, lat, depth].
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import httpx

from app.oracle import fusion
from app.oracle.official import distance_km

MEASURE = "shindo"
TIMEOUT = 10.0
JMA_URL = "https://www.jma.go.jp"
USGS_URL = "https://earthquake.usgs.gov"
# The agency's ten classes on one axis: "lower" is the class, "upper" half a step above it.
CLASSES = {"1": 1.0, "2": 2.0, "3": 3.0, "4": 4.0, "5-": 5.0, "5+": 5.5, "6-": 6.0, "6+": 6.5, "7": 7.0}
_POSITION = re.compile(r"^([+-]\d{1,2}(?:\.\d+)?)([+-]\d{1,3}(?:\.\d+)?)(?:[+-]\d+)?/")


class SeismicNotReady(RuntimeError):
    """An agency did not answer, or its answer could not be read."""


@dataclass(frozen=True)
class Quake:
    source: str                  # "jma" or "usgs"
    event_id: str                # the agency's own identifier
    at: int                      # origin time, Unix seconds
    lat: float
    lon: float
    magnitude: Optional[float]
    cities: Mapping[str, float]  # jma only: municipality code -> intensity observed there

    def describe(self) -> str:
        when = datetime.fromtimestamp(self.at, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        size = "" if self.magnitude is None else f" M{self.magnitude:g}"
        return f"{self.source} {self.event_id}{size} of {when}, {self.lat:.1f}N {self.lon:.1f}E"


def config(rules: Mapping[str, Any]) -> Dict[str, Any]:
    declared = rules.get("oracle", {}).get("seismic", {}) or {}
    usgs = declared.get("usgs", {}) or {}
    return {"max_age": int(declared.get("max_age_minutes", 1440)) * 60,
            "official": {str(c): str(s) for c, s in (declared.get("official", {}) or {}).items() if str(s) == "jma"},
            "codes": {str(z): str(c) for z, c in (declared.get("codes", {}) or {}).items()},
            "min_magnitude": float(usgs.get("min_magnitude", 4.5)), "match_km": float(usgs.get("match_km", 100)),
            "match_seconds": int(usgs.get("match_seconds", 120)), "quiet_km": float(usgs.get("quiet_km", 300))}


def city_code(zone: str, rules: Mapping[str, Any]) -> str:
    """The agency's municipality code for a zone, or '' when the zone has none."""
    named = config(rules)["codes"].get(zone)
    if named:
        return named
    parts = zone.split("-")
    if len(parts) == 3 and parts[0] == "JP" and len(parts[1]) == 2 and len(parts[2]) == 3 and (parts[1] + parts[2]).isdigit():
        return parts[1] + parts[2] + "00"
    return ""


def _get(client: httpx.Client, path: str, params: Optional[Mapping[str, str]], who: str) -> Any:
    try:
        response = client.get(path, params=params)
    except httpx.HTTPError as exc:
        raise SeismicNotReady(f"{who} did not answer ({type(exc).__name__})") from None
    if response.status_code != 200:
        raise SeismicNotReady(f"{who} answered HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise SeismicNotReady(f"{who}'s answer is not JSON") from None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _iso(value: Any) -> Optional[int]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(parsed.timestamp()) if parsed.tzinfo else None


def _jma_quake(entry: Any) -> Optional[Quake]:
    """One report of the list, when it is a report of hypocentre and intensity that can be read.
    The other kinds (a first flash with no municipality, a hypocentre alone, a distant
    earthquake) carry no intensity per municipality and are not read."""
    if not isinstance(entry, dict):
        return None
    cities: Dict[str, float] = {}
    for prefecture in entry.get("int") or []:
        for city in (prefecture.get("city") if isinstance(prefecture, dict) else None) or []:
            value = CLASSES.get(str(city.get("maxi"))) if isinstance(city, dict) else None
            if value is not None and isinstance(city.get("code"), str):
                cities[city["code"]] = max(value, cities.get(city["code"], 0.0))
    at = _iso(entry.get("at"))
    position = _POSITION.match(entry["cod"]) if isinstance(entry.get("cod"), str) else None
    if not cities or at is None or position is None or not isinstance(entry.get("eid"), str):
        return None
    lat, lon = float(position.group(1)), float(position.group(2))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None  # the agency's later corrections give degrees and minutes run together: not this shape
    return Quake("jma", entry["eid"], at, lat, lon, _number(entry.get("mag")), cities)


def jma(client: Optional[httpx.Client] = None) -> List[Quake]:
    """The earthquakes of the agency's list that carry an intensity per municipality. When the
    agency reissued a report, the last one issued stands."""
    own = client is None
    client = client or httpx.Client(base_url=JMA_URL, timeout=TIMEOUT)
    try:
        listed = _get(client, "/bosai/quake/data/list.json", None, "the agency")
    finally:
        if own:
            client.close()
    if not isinstance(listed, list):
        raise SeismicNotReady("the agency's list of earthquakes is not a list")
    latest: Dict[str, Tuple[str, Quake]] = {}
    for entry in listed:
        quake = _jma_quake(entry)
        if quake is None:
            continue
        issued = str(entry.get("ctt", ""))
        if quake.event_id not in latest or issued > latest[quake.event_id][0]:
            latest[quake.event_id] = (issued, quake)
    return [quake for _, quake in latest.values()]


def usgs(client: Optional[httpx.Client], lat: float, lon: float, radius_km: float, start: float, end: float,
         min_magnitude: float) -> List[Quake]:
    """What the USGS catalogue holds around a place between two times."""
    stamp = lambda seconds: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds))
    own = client is None
    client = client or httpx.Client(base_url=USGS_URL, timeout=TIMEOUT)
    try:
        body = _get(client, "/fdsnws/event/1/query", {
            "format": "geojson", "starttime": stamp(start), "endtime": stamp(end), "latitude": f"{lat:.3f}",
            "longitude": f"{lon:.3f}", "maxradiuskm": f"{radius_km:g}", "minmagnitude": f"{min_magnitude:g}"}, "the USGS")
    finally:
        if own:
            client.close()
    features = body.get("features") if isinstance(body, dict) else None
    if not isinstance(features, list):
        raise SeismicNotReady("the USGS's answer carries no list of earthquakes")
    out = []
    for feature in features:
        properties = feature.get("properties") if isinstance(feature, dict) else None
        point = (feature.get("geometry") or {}).get("coordinates") if isinstance(feature, dict) else None
        when = _number(properties.get("time")) if isinstance(properties, dict) else None
        if when is None or not isinstance(point, list) or len(point) < 2 or _number(point[0]) is None or _number(point[1]) is None:
            continue
        out.append(Quake("usgs", str(feature.get("id", "")), int(when / 1000), float(point[1]), float(point[0]),
                         _number(properties.get("mag")), {}))
    return out


def evidence(hazard: str, zones: Iterable[str], rules: Mapping[str, Any], jma_client: Optional[httpx.Client] = None,
             usgs_client: Optional[httpx.Client] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Read the two agencies now for these zones. Same shape as sources.evidence:
    {'readings', 'basis', 'notes', 'detail', 'at'}."""
    from app.oracle import sources  # local import: sources sends the earthquake here

    cfg = config(rules)
    now = time.time() if now is None else float(now)
    asked = {zone: city_code(zone, rules) for zone in sorted(set(zones))}
    asked = {zone: code for zone, code in asked.items() if code and zone.split("-", 1)[0] in cfg["official"]}
    if not asked:
        raise sources.SourceNotReady("no agency observes seismic intensity in these zones")
    notes: List[str] = []

    def note(text: str) -> None:
        if text not in notes:
            notes.append(text)

    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    basis: Dict[str, Dict[str, Any]] = {
        "primary": {"provider": "jma", "product": "seismic intensity observed in the municipality", "measure": MEASURE,
                    "read_at": stamp, "values": {}, "events": {}},
        "confirm": {"provider": "usgs", "product": "earthquake catalogue: the same earthquake, located independently",
                    "measure": MEASURE, "read_at": stamp, "values": {}, "events": {}}}
    readings: Dict[str, Dict[str, float]] = {"primary": {}, "confirm": {}}
    detail: Dict[str, Dict[str, Any]] = {zone: {} for zone in asked}

    felt: Dict[str, Tuple[float, Optional[Quake]]] = {}  # zone -> strongest intensity observed, and its earthquake
    try:
        recent = [q for q in jma(jma_client) if -600 <= now - q.at <= cfg["max_age"]]
    except SeismicNotReady as exc:
        note(f"official source: {exc}")
    else:
        for zone, code in asked.items():
            best: Tuple[float, Optional[Quake]] = (0.0, None)
            for quake in recent:
                if quake.cities.get(code, 0.0) > best[0]:
                    best = (quake.cities[code], quake)
            felt[zone] = best
            readings["primary"][zone] = fusion.measure_subscore(hazard, best[0], rules)
            basis["primary"]["values"][zone] = best[0]
            basis["primary"]["events"][zone] = best[1].describe() if best[1] else "no intensity observed in any recent earthquake"
            detail[zone].update(observed=best[0], earthquake=basis["primary"]["events"][zone])

    matched: Dict[str, Optional[Quake]] = {}        # jma event -> the USGS's earthquake, None when it has none
    quiet: Dict[Tuple[float, float], Optional[bool]] = {}  # place -> the USGS saw nothing around it
    for zone, (intensity, quake) in felt.items():
        try:
            if quake is not None:
                if quake.event_id not in matched:
                    found = usgs(usgs_client, quake.lat, quake.lon, cfg["match_km"], quake.at - cfg["match_seconds"],
                                 quake.at + cfg["match_seconds"], cfg["min_magnitude"])
                    matched[quake.event_id] = min(found, key=lambda q: distance_km(q.lat, q.lon, quake.lat, quake.lon),
                                                  default=None)
                other = matched[quake.event_id]
                if other is None:
                    value, said = 0.0, f"the USGS has no earthquake of magnitude {cfg['min_magnitude']:g} or more at that time and place"
                    note(f"{zone}: {said}: it does not confirm {quake.describe()}")
                else:
                    value, said = intensity, (f"{other.describe()}, {distance_km(other.lat, other.lon, quake.lat, quake.lon):.0f} km "
                                              f"and {abs(other.at - quake.at)} s from the agency's")
            else:
                at = sources.position(zone, rules)
                if at is None:
                    note(f"{zone} has no position in the rules: the USGS cannot be asked about it")
                    continue
                place = (round(at[0], 1), round(at[1], 1))
                if place not in quiet:
                    quiet[place] = not usgs(usgs_client, at[0], at[1], cfg["quiet_km"], now - cfg["max_age"], now + 600,
                                            cfg["min_magnitude"])
                if not quiet[place]:
                    note(f"{zone}: the USGS has an earthquake within {cfg['quiet_km']:g} km that the agency does not "
                         f"report for this ward: it has no intensity of its own to give, no reading")
                    continue
                value, said = 0.0, f"no earthquake of magnitude {cfg['min_magnitude']:g} or more within {cfg['quiet_km']:g} km"
        except SeismicNotReady as exc:
            note(f"confirmation source: {exc}")
            break
        readings["confirm"][zone] = fusion.measure_subscore(hazard, value, rules)
        basis["confirm"]["values"][zone] = value
        basis["confirm"]["events"][zone] = said
        detail[zone].update(confirmed=value, usgs=said)

    readings = {role: values for role, values in readings.items() if values}
    return {"readings": readings, "basis": {role: basis[role] for role in readings}, "notes": notes,
            "detail": detail, "at": int(now)}

"""The official typhoon bulletin of a country: the first of the two signals that unlock funds.

A typhoon is paid when two things are true at the same moment, each read by its own agent:

    official   the country's meteorological agency says a typhoon is active and the ward is
               inside its storm area (this module)
    wind       the instruments measure that wind in the city right now (app/oracle/sources.py)

Neither is enough alone. Wind without a bulletin is a gale, not a typhoon; a bulletin without
wind is a typhoon that has not arrived, or has passed.

One adapter per country. An adapter turns the agency's own feed into `Bulletin`s, the only
shape the rest of the system knows; adding a country is one function here and one line under
`oracle.official` in rules.yaml:

    oracle:
      official:
        JP: {source: jma, max_age_minutes: 200, asymmetric: mean}

`asymmetric` says which radius places a ward when the agency gives two for a cyclone that is
not round: `narrow` (the default, the short side) or `mean` (the average of the two).

A zone belongs to the country its code starts with (JP-27-104 is in JP). A zone whose country
has no adapter gets no official reading: its agent abstains, and nothing is paid from
instruments alone.

Japan: the Japan Meteorological Agency publishes its typhoon information as JSON for its own
web page, https://www.jma.go.jp/bosai/typhoon/ , with no key. The list of active cyclones
(`targetTc.json`) was read on 10 December 2026 and was empty, as it should be in December. The
detail of an active cyclone (`specifications.json`) could therefore not be read from the live
feed, and the agency keeps no file of a past cyclone. Its field names were checked instead
against the code of the agency's own typhoon page, which loads that file: a list of blocks,
`name`, `validtime.JST`, `position.deg`, `maximumWind.sustained["m/s"]`, `stormWarning` and
`galeWarning` with `range.km`, and the current state is the block whose `advancedHours` is 0.
`_jma_bulletin` follows that, and gives no bulletin when it does not find a position, a time
and a wind. It has still never parsed a real bulletin. A bulletin that cannot be read pays nothing.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

import httpx

TIMEOUT = 10.0
STORM_WIND = 25.0   # m/s: the wind of the "storm area" of a bulletin (JMA: 25 m/s or more)
GALE_WIND = 15.0    # m/s: the wind of its "gale area" (JMA: 15 m/s or more)
JMA_URL = "https://www.jma.go.jp"


class OfficialNotReady(RuntimeError):
    """The agency did not answer, or its answer could not be read."""


@dataclass(frozen=True)
class Bulletin:
    source: str             # the adapter's name, for example "jma"
    storm_id: str           # the agency's own identifier
    name: str
    issued_at: int          # Unix seconds: the time the analysis is valid for
    lat: float
    lon: float
    max_wind: float         # m/s, maximum sustained wind near the centre
    storm_radius_km: float  # 25 m/s or more inside, on the narrow side; 0 when the cyclone has no storm area
    gale_radius_km: float   # 15 m/s or more inside, on the narrow side; 0 when it has none
    storm_wide_km: float = 0.0  # the same two areas on their wide side, when the cyclone is not round;
    gale_wide_km: float = 0.0   # 0 means the agency gave one radius only

    def radii(self, asymmetric: str = "narrow") -> Tuple[float, float]:
        """(storm, gale) radius used to place a ward. 'narrow': the short side, a ward counts
        only where the area reaches in every direction. 'mean': the average of the two sides,
        which is how the agency itself sizes a cyclone that is not round."""
        storm_wide, gale_wide = self.storm_wide_km or self.storm_radius_km, self.gale_wide_km or self.gale_radius_km
        if asymmetric == "mean":
            return (self.storm_radius_km + storm_wide) / 2, (self.gale_radius_km + gale_wide) / 2
        return self.storm_radius_km, self.gale_radius_km

    def describe(self, lat: float, lon: float) -> str:
        """One line for the signed basis: which bulletin, from when, and how far."""
        issued = datetime.fromtimestamp(self.issued_at, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        span = lambda narrow, wide: f"{narrow:g} km" if not wide or wide == narrow else f"{narrow:g} to {wide:g} km"
        return (f"{self.source} {self.storm_id} {self.name}".strip() + f", analysis of {issued}, centre "
                f"{self.lat:.1f}N {self.lon:.1f}E at {distance_km(self.lat, self.lon, lat, lon):.0f} km, "
                f"{self.max_wind:g} m/s, storm area {span(self.storm_radius_km, self.storm_wide_km)}, "
                f"gale area {span(self.gale_radius_km, self.gale_wide_km)}")


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def local_wind(bulletin: Bulletin, lat: float, lon: float, asymmetric: str = "narrow") -> float:
    """What the bulletin says about the sustained wind at a place, in m/s. An estimate from the
    two radii the agency publishes, not a measurement: the maximum at the centre, 25 m/s at the
    edge of the storm area, 15 m/s at the edge of the gale area, linear in between, and nothing
    outside. The instruments say what the wind really is; this says whether the place is inside
    the typhoon."""
    d = distance_km(bulletin.lat, bulletin.lon, lat, lon)
    storm, gale = bulletin.radii(asymmetric)
    if storm > 0 and d <= storm:
        return round(STORM_WIND + (max(bulletin.max_wind, STORM_WIND) - STORM_WIND) * (1 - d / storm), 1)
    if gale > storm and d <= gale:
        wind = round(GALE_WIND + (STORM_WIND - GALE_WIND) * (1 - (d - storm) / (gale - storm)), 1)
        return min(wind, STORM_WIND - 0.1)  # outside the storm area stays under its wind, rounding included
    return 0.0


# ------------------------------------------------------------------ Japan: JMA
def _get(client: httpx.Client, path: str) -> Any:
    try:
        response = client.get(path)
    except httpx.HTTPError as exc:
        raise OfficialNotReady(f"the agency did not answer ({type(exc).__name__})") from None
    if response.status_code != 200:
        raise OfficialNotReady(f"the agency answered HTTP {response.status_code} on {path}")
    try:
        return response.json()
    except ValueError:
        raise OfficialNotReady(f"the agency's answer on {path} is not JSON") from None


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


def _time(value: Any) -> Optional[int]:
    """Unix seconds from an ISO 8601 time, or from {'UTC': ..., 'JST': ...}. A time given under
    'JST' with no offset is Japan time (UTC+9); any other time with no offset is not read."""
    zone = None
    if isinstance(value, dict):
        if isinstance(value.get("UTC"), str):
            value, zone = value["UTC"], timezone.utc
        else:
            value, zone = value.get("JST"), timezone(timedelta(hours=9))
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if zone is None:
            return None
        parsed = parsed.replace(tzinfo=zone)
    return int(parsed.timestamp())


def _radii_km(area: Any) -> List[float]:
    """Every radius in kilometres found under a warning area, whatever its nesting (a cyclone
    that is not round has a wide side and a narrow side)."""
    found: List[float] = []
    if isinstance(area, dict):
        for key, value in area.items():
            if key == "km":
                number = _number(value)
                if number is not None:
                    found.append(number)
            else:
                found.extend(_radii_km(value))
    elif isinstance(area, list):
        for item in area:
            found.extend(_radii_km(item))
    return found


def _jma_bulletin(storm_id: str, parts: Any) -> Optional[Bulletin]:
    """The analysis (the current state, not a forecast) from one cyclone's specifications. When
    an area is not round its narrow side is kept: a ward is counted inside only where the
    agency's area reaches in every direction."""
    if not isinstance(parts, list):
        return None
    name, analysis, labelled, unlabelled = "", None, None, None
    for part in parts:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("name"), dict):
            name = str(part["name"].get("en") or part["name"].get("jp") or "")
        if "position" not in part:
            continue
        # The agency's own page takes the block whose advancedHours is 0 as the current state
        # (1 is the one-hour estimate, more is a forecast). That is the rule followed here.
        hours = _number(part.get("advancedHours"))
        label = part.get("part")
        if hours is not None:
            if hours == 0 and analysis is None:
                analysis = part
        elif isinstance(label, dict) and str(label.get("en", "")).lower() == "analysis":
            labelled = labelled or part
        elif label is None:
            unlabelled = unlabelled or part
    # Without advancedHours: a block named as the analysis, else the first block with a position.
    analysis = analysis or labelled or unlabelled
    if analysis is None:
        return None
    position = analysis.get("position")
    degrees = position.get("deg") if isinstance(position, dict) else None
    lat, lon = (_number(degrees[0]), _number(degrees[1])) if isinstance(degrees, list) and len(degrees) == 2 else (None, None)
    issued = _time(analysis.get("validtime"))
    wind = analysis.get("maximumWind")
    sustained = wind.get("sustained") if isinstance(wind, dict) else None
    max_wind = _number(sustained.get("m/s")) if isinstance(sustained, dict) else None
    storm = _radii_km(analysis.get("stormWarning"))
    gale = _radii_km(analysis.get("galeWarning"))
    if lat is None or lon is None or issued is None or max_wind is None:
        return None
    return Bulletin("jma", storm_id, name, issued, lat, lon, max_wind,
                    min(storm) if storm else 0.0, min(gale) if gale else 0.0,
                    max(storm) if storm else 0.0, max(gale) if gale else 0.0)


def jma(client: Optional[httpx.Client] = None) -> List[Bulletin]:
    """Every active cyclone the Japan Meteorological Agency is tracking, as bulletins."""
    own = client is None
    client = client or httpx.Client(base_url=JMA_URL, timeout=TIMEOUT)
    try:
        active = _get(client, "/bosai/typhoon/data/targetTc.json")
        if not isinstance(active, list):
            raise OfficialNotReady("the agency's list of active cyclones is not a list")
        out: List[Bulletin] = []
        for entry in active:
            storm_id = str(entry.get("tropicalCyclone", "")) if isinstance(entry, dict) else ""
            if not storm_id.isalnum():
                continue
            bulletin = _jma_bulletin(storm_id, _get(client, f"/bosai/typhoon/data/{storm_id}/specifications.json"))
            if bulletin is None:
                raise OfficialNotReady(f"the bulletin of {storm_id} could not be read")
            out.append(bulletin)
        return out
    finally:
        if own:
            client.close()


ADAPTERS: Dict[str, Callable[[Optional[httpx.Client]], List[Bulletin]]] = {"jma": jma}


# ------------------------------------------------------------------ what the oracle reads
def config(rules: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """country -> {'source', 'max_age_minutes'} for the countries that have an official source."""
    declared = rules.get("oracle", {}).get("official", {}) or {}
    return {str(country): {"source": str(cfg["source"]), "max_age_minutes": int(cfg["max_age_minutes"]),
                           "asymmetric": "mean" if cfg.get("asymmetric") == "mean" else "narrow"}
            for country, cfg in declared.items() if str(cfg.get("source")) in ADAPTERS}


def country_of(zone: str) -> str:
    return zone.split("-", 1)[0]


Feed = Callable[[float], List[Bulletin]]   # the bulletins known at a given time: a replay of the agency's archive


def read(country: str, rules: Mapping[str, Any], client: Optional[httpx.Client] = None,
         now: Optional[float] = None, feed: Optional[Feed] = None) -> Tuple[List[Bulletin], List[str]]:
    """The bulletins in force for a country now, and what was set aside and why. A bulletin
    older than the country's `max_age_minutes` is not in force: it describes where the typhoon
    was, not where it is."""
    cfg = config(rules).get(country)
    if cfg is None:
        raise OfficialNotReady(f"no official source is declared for {country}")
    limit = cfg["max_age_minutes"] * 60
    now = time.time() if now is None else now
    fresh, notes = [], []
    for bulletin in (feed(now) if feed is not None else ADAPTERS[cfg["source"]](client)):
        age = now - bulletin.issued_at
        if age > limit:
            notes.append(f"{bulletin.storm_id}: analysis {age / 60:.0f} minutes old, more than the "
                         f"{cfg['max_age_minutes']} allowed: set aside")
        elif age < -600:
            notes.append(f"{bulletin.storm_id}: analysis dated in the future: set aside")
        else:
            fresh.append(bulletin)
    return fresh, notes


def strongest(bulletins: Iterable[Bulletin], lat: float, lon: float,
              asymmetric: str = "narrow") -> Tuple[float, Optional[Bulletin]]:
    """The highest local wind any bulletin gives a place, and the bulletin that gives it."""
    best: Tuple[float, Optional[Bulletin]] = (0.0, None)
    for bulletin in bulletins:
        wind = local_wind(bulletin, lat, lon, asymmetric)
        if wind > best[0]:
            best = (wind, bulletin)
    return best

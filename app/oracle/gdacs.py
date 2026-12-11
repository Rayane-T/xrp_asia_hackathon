"""A third party's word that the disaster is real, kept as evidence. It never decides a payment.

The Global Disaster Alert and Coordination System (GDACS, run by the United Nations and the
European Commission) lists the earthquakes, tropical cyclones and floods it has assessed, each
with an alert level (Green, Orange, Red) that estimates the humanitarian impact. Every reading
of the oracle looks for the alert that matches it, and what it finds is signed with the reading
and goes into the evidence of the attestation: an auditor can later see that the disaster paid
for is one the world's alert system also recorded.

It does not gate anything, for three reasons read from the feed itself on 11 December 2026:

    it is late         the Kumamoto earthquake of 18 November 2026, 17:22 UTC, was published at
                       18:02; a flood can take days
    it is not always   its earthquakes come from the USGS (source NEIC), the agency the
    a third voice      earthquake's second agent already reads; its floods come from GloFAS,
                       its cyclones from the regional centres
    it is incomplete   it has no heatwave, and a local flood may never be listed

So GDACS that does not answer, or that lists nothing, changes no reading and no score.

The feed: https://www.gdacs.org/gdacsapi/api/events/geteventlist/SEARCH with `eventlist` (EQ, TC,
FL), `fromDate`, `toDate` and `alertlevel`. It answers a GeoJSON FeatureCollection of points
(the centroid of each event), 100 at most, or HTTP 204 with no body when it has nothing.
Declared in rules.yaml under oracle.corroboration. GDACS_URL in the environment replaces the
address; set empty, nothing is asked (the tests do that).
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

import httpx

from app.oracle.official import distance_km

PROVIDER = "gdacs"
URL = "https://www.gdacs.org"
TIMEOUT = 6.0   # a reading does not wait long for evidence it can do without
PATH = "/gdacsapi/api/events/geteventlist/SEARCH"


class NotRead(RuntimeError):
    """GDACS did not answer, or its answer could not be read."""


def config(hazard: str, rules: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """{'type', 'km', 'days'} for a hazard GDACS can be asked about, or None."""
    declared = rules.get("oracle", {}).get("corroboration", {}) or {}
    mine = (declared.get("hazards", {}) or {}).get(hazard)
    if str(declared.get("source")) != PROVIDER or not isinstance(mine, dict) or mine.get("type") not in ("EQ", "TC", "FL"):
        return None
    return {"type": str(mine["type"]), "km": float(mine.get("km", 300)), "days": int(declared.get("days", 3))}


def address() -> str:
    return os.environ.get("GDACS_URL", URL).rstrip("/")


def _when(value: Any) -> Optional[int]:
    """Unix seconds from one of the feed's times, which carry no offset and are UTC."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp())


def events(kind: str, start: float, end: float, client: Optional[httpx.Client] = None) -> List[Dict[str, Any]]:
    """The events of one type GDACS lists between two days, each as
    {'id', 'alert', 'what', 'from', 'to', 'source', 'lat', 'lon'}."""
    day = lambda seconds: time.strftime("%Y-%m-%d", time.gmtime(seconds))
    own = client is None
    client = client or httpx.Client(base_url=address(), timeout=TIMEOUT)
    try:
        response = client.get(PATH, params={"eventlist": kind, "fromDate": day(start), "toDate": day(end),
                                            "alertlevel": "Green;Orange;Red"})
    except httpx.HTTPError as exc:
        raise NotRead(f"GDACS did not answer ({type(exc).__name__})") from None
    finally:
        if own:
            client.close()
    if response.status_code == 204:
        return []
    if response.status_code != 200:
        raise NotRead(f"GDACS answered HTTP {response.status_code}")
    try:
        features = response.json().get("features")
    except (ValueError, AttributeError):
        raise NotRead("GDACS's answer is not a list of events") from None
    if not isinstance(features, list):
        raise NotRead("GDACS's answer is not a list of events")
    out = []
    for feature in features:
        properties = feature.get("properties") if isinstance(feature, dict) else None
        geometry = feature.get("geometry") if isinstance(feature, dict) else None
        point = geometry.get("coordinates") if isinstance(geometry, dict) and geometry.get("type") == "Point" else None
        if not isinstance(properties, dict) or not isinstance(point, list) or len(point) < 2:
            continue
        began, ended = _when(properties.get("fromdate")), _when(properties.get("todate"))
        if began is None or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in point[:2]):
            continue
        severity = properties.get("severitydata")
        out.append({"id": f"{properties.get('eventtype', kind)} {properties.get('eventid', '')}".strip(),
                    "alert": str(properties.get("alertlevel", "")),
                    "what": str(severity.get("severitytext", "")).strip() if isinstance(severity, dict) else "",
                    "name": str(properties.get("name", "")), "from": began, "to": ended if ended is not None else began,
                    "source": str(properties.get("source", "")), "lat": float(point[1]), "lon": float(point[0])})
    return out


def corroborate(hazard: str, places: Mapping[str, Tuple[float, float]], rules: Mapping[str, Any],
                now: Optional[float] = None, client: Optional[httpx.Client] = None) -> Optional[Dict[str, Any]]:
    """What GDACS lists near these zones for this hazard: {'provider', 'asked', 'events': [text],
    'zones': {zone: [event id]}}. None when the hazard is not one GDACS knows, when nothing is
    declared, or when it is switched off. Raises NotRead when it could not be read."""
    cfg = config(hazard, rules)
    if cfg is None or not places or (client is None and not address()):
        return None
    now = time.time() if now is None else float(now)
    start = now - cfg["days"] * 86400
    listed = events(cfg["type"], start - 4 * 86400, now + 86400, client)   # a cyclone or a flood began days before
    near: Dict[str, List[str]] = {}
    texts: Dict[str, str] = {}
    for event in listed:
        if event["to"] < start or event["from"] > now + 600:
            continue
        for zone, (lat, lon) in sorted(places.items()):
            distance = distance_km(event["lat"], event["lon"], lat, lon)
            if distance > cfg["km"]:
                continue
            near.setdefault(zone, []).append(event["id"])
            if event["id"] not in texts:
                began = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(event["from"]))
                texts[event["id"]] = (f"{event['id']} {event['alert']}: {event['name']}, {event['what']}, from {began}, "
                                      f"source {event['source']}, {distance:.0f} km from {zone}").replace(", ,", ",")
    asked = f"{cfg['type']} within {cfg['km']:g} km, last {cfg['days']} days"
    return {"provider": PROVIDER, "asked": asked, "read_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "events": [texts[key] for key in sorted(texts)] or ["no alert listed"], "zones": near}

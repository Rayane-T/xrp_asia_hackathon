"""The live view of the coordinator: the wards of the latest reading drawn on a small map, and
beside it what the ledger holds for the disaster that reading led to.

The map is drawn by the server as SVG: the page's Content-Security-Policy allows no inline
script and no third-party library. `wards` is pure, so the drawing can be tested without a
database; `ledger` reads the cache of the ledger kept in Postgres.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Mapping, Optional, Sequence

from app import db

WIDTH, HEIGHT = 560, 300
TOP, BOTTOM = 46, 22          # room for the city's name above the wards, and below them
DOT_SPAN = 90                 # width given to the wards themselves; their names sit in a column beside
LABEL_GAP = 40                # least distance between two names in the column
STATES = {"paid": "both signals: paid", "partial": "one signal only: not paid",
          "running": "already followed by a disaster", "quiet": "nothing"}
FEED = 7


def _figure(value: Any) -> str:
    if value is None or value == "":
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return f"{value:g}"
    return str(value)


def state(verdict: str) -> str:
    """Which of the four colours a ward takes, from the watch's verdict on it."""
    if verdict.endswith("here now") or verdict.startswith("stronger now"):
        return "paid"
    if "followed by its reviews" in verdict:
        return "running"
    if "not paid" in verdict:
        return "partial"
    return "quiet"


def wards(rules: Mapping[str, Any], names: Mapping[str, str],
          shown: Mapping[str, Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Pure. One panel per city, each with its wards placed by latitude and longitude.

    shown: per zone, {"state", "official", "measured", "verdict"}; a zone left out is drawn quiet.
    """
    places = rules["oracle"]["instruments"]["zones"]
    cities: Dict[str, List[str]] = {}
    for zone, place in sorted(places.items()):
        if place.get("at"):
            cities.setdefault(place["city"], []).append(zone)
    order = sorted(cities, key=lambda c: (-len(cities[c]), c))
    weights = {c: 2 + min(len(cities[c]), 4) for c in order}
    total = sum(weights.values()) or 1
    panels, left = [], 0.0
    for city in order:
        width = WIDTH * weights[city] / total
        zones = cities[city]
        lats = [places[z]["at"][0] for z in zones]
        lons = [places[z]["at"][1] for z in zones]
        lat_span, lon_span = (max(lats) - min(lats)) or 1.0, (max(lons) - min(lons)) or 1.0
        many = len(zones) > 1
        dots = []
        for zone in zones:
            lat, lon = places[zone]["at"]
            x = left + 34 + ((lon - min(lons)) / lon_span * DOT_SPAN if many else 0)
            y = TOP + ((max(lats) - lat) / lat_span * (HEIGHT - TOP - BOTTOM - 30) + 15 if many
                       else (HEIGHT - TOP - BOTTOM) / 2)
            seen = shown.get(zone, {})
            dots.append({"zone": zone, "name": names.get(zone, zone), "x": round(x, 1), "y": round(y, 1),
                         "state": seen.get("state", "quiet"), "verdict": seen.get("verdict", ""),
                         "official": _figure(seen.get("official")), "measured": _figure(seen.get("measured")),
                         "read": "official" in seen or "measured" in seen, "tier": seen.get("tier")})
        # The names go in one column, top to bottom in the order of the wards, never closer than LABEL_GAP.
        dots.sort(key=lambda d: d["y"])
        at = TOP + 6.0
        for d in dots:
            at = max(at, d["y"])
            d["label_y"] = round(at, 1)
            at += LABEL_GAP
        over = (dots[-1]["label_y"] + 16) - (HEIGHT - 4) if dots else 0
        for d in dots:
            d["label_y"] = round(d["label_y"] - max(over, 0), 1)
            d["label_x"] = round(left + 34 + (DOT_SPAN if many else 0) + 30, 1)
        panels.append({"city": city.title(), "x": round(left, 1), "width": round(width, 1), "wards": dots})
        left += width
    return panels


def from_check(check: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {zone: {"state": state(z.get("verdict", "")), "verdict": z.get("verdict", ""),
                   "official": z.get("official"), "measured": z.get("measured")}
            for zone, z in check.get("zones", {}).items()}


def ledger(disaster: Optional[Mapping[str, Any]], signers: int) -> Dict[str, Any]:
    """What the ledger holds for this disaster, and the latest transactions of the whole system."""
    out: Dict[str, Any] = {"disaster": disaster, "signers": signers, "states": {}, "created": 0, "amount": 0,
                           "released": 0, "attested": False}
    if disaster:
        for row in db.query("SELECT state, count(*) AS n, COALESCE(sum(amount), 0) AS total FROM allocations "
                            "WHERE disaster_id = %s GROUP BY state", (disaster["id"],)):
            out["states"][row["state"]] = row
        live = [r for s, r in out["states"].items() if s not in ("pending", "failed")]
        out["created"] = sum(r["n"] for r in live)
        out["amount"] = sum(r["total"] for r in live)
        out["released"] = out["states"].get("released", {}).get("n", 0)
        out["attested"] = len(disaster.get("attestation_hash") or "") == 64
    out["feed"] = db.query(
        "SELECT * FROM ("
        " SELECT created_at AS at, 'Attestation' AS kind, id AS what, attestation_hash AS hash FROM disasters"
        "  WHERE length(attestation_hash) = 64"
        " UNION ALL SELECT created_at, 'EscrowCreate', 'household #' || household_id || ' · ' || amount || ' RLUSD', create_hash"
        "  FROM allocations WHERE create_hash IS NOT NULL"
        " UNION ALL SELECT updated_at, 'EscrowFinish', 'household #' || household_id || ' · ' || amount || ' RLUSD', finish_hash"
        "  FROM allocations WHERE finish_hash IS NOT NULL"
        " UNION ALL SELECT updated_at, 'EscrowCancel', 'household #' || household_id || ' · ' || amount || ' RLUSD', cancel_hash"
        "  FROM allocations WHERE cancel_hash IS NOT NULL"
        ") t ORDER BY at DESC LIMIT %s", (FEED,))
    return out


def view(rules: Mapping[str, Any], checks: Sequence[Mapping[str, Any]],
         signers_of: Any) -> Dict[str, Any]:
    """Everything the live fragment shows. The map follows whichever is newer: the watch's latest
    reading, or the latest disaster on record (one injected by hand has no reading)."""
    names = {z["zone_code"]: z["name"] for z in db.query("SELECT zone_code, name FROM zones")}
    disaster = db.one("SELECT * FROM disasters ORDER BY created_at DESC LIMIT 1")
    check = checks[-1] if checks else None
    born = disaster["created_at"].timestamp() if disaster else 0
    if check and disaster and check.get("disaster") != disaster["id"] and born > check["at"]:
        check = None                      # a disaster started after the reading: the map shows it
    quiet = bool(check) and not check.get("disaster")   # a reading that attested nothing: nothing on the ledger for it
    on_ledger = None if quiet else disaster
    if check:
        shown, hazard = from_check(check), check.get("hazard", "typhoon")
        columns = list(check.get("columns") or ("Official bulletin (m/s)", "Measured now (m/s)"))
    elif disaster:
        hazard, columns = disaster["hazard"], ["Score", "Tier"]
        shown = {r["zone_code"]: {"state": "paid" if r["tier"] else "quiet", "official": float(r["score"]),
                                  "measured": r["tier"], "verdict": f"score {r['score']:g}, tier {r['tier']}"}
                 for r in db.query("SELECT zone_code, score, tier FROM zone_scores WHERE disaster_id = %s",
                                   (disaster["id"],))}
    else:
        shown, hazard, columns = {}, "", []
    steps: List[Mapping[str, Any]] = []
    for c in reversed(checks if check else []):   # the readings of the run in progress, back to its first step
        steps.insert(0, dict(c, when=time.strftime("%H:%M:%S", time.localtime(c["at"]))))
        if c.get("label", "").startswith("1/") or len(steps) == 8:
            break
    return {"panels": wards(rules, names, shown), "hazard": hazard, "columns": columns, "check": check,
            "steps": steps, "width": WIDTH, "height": HEIGHT, "legend": STATES,
            "paid": sorted(names.get(z, z) for z, s in shown.items() if s["state"] == "paid"),
            "ledger": ledger(on_ledger, signers_of(on_ledger["id"]) if on_ledger else 0),
            "latest": disaster}

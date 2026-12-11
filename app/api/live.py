"""The live view of the coordinator: the wards of the latest reading drawn on a small map, and
beside it what the ledger holds for the disaster that reading led to.

The scene is drawn in the browser by the dashboard's own script, from the JSON `scene` gives:
the page's Content-Security-Policy allows no inline script and no third-party library.
`scene` is pure; `ledger` reads the cache of the ledger kept in Postgres.
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence

from app import db
from app.oracle import watch

NAMED = re.compile(r"[A-Z]{2}-(?:SIM|LIVE)-\d+")
STEP = re.compile(r"^(\d+)/(\d+) ")   # a played reading is labelled "2/4 ..."
STATES = {"paid": "both signals: paid", "partial": "one signal only: not paid",
          "running": "already followed by a disaster", "quiet": "nothing"}
FEED = 7
STARTED = time.time()   # disasters older than this process are not drawn on the map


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


def scene(rules: Mapping[str, Any], names: Mapping[str, str], shown: Mapping[str, Mapping[str, Any]],
          check: Optional[Mapping[str, Any]], hazard: str, held: Mapping[str, Any]) -> Dict[str, Any]:
    """Pure. What the animated scene needs, as plain JSON: where each ward is and what the two
    sources say of it, how far the play has got, and what the ledger holds. The browser draws it
    and moves it between two readings (app/web/static/app.js)."""
    places = watch.replay_rules(rules)["oracle"]["instruments"]["zones"]
    step = STEP.match((check or {}).get("label", ""))
    number, total = (int(step.group(1)), int(step.group(2))) if step else (1, 1)
    disaster = held.get("disaster") or {}
    told = dict(watch.SCENES.get(hazard, {})) if check and check.get("simulated") and step else {}
    if hazard == "typhoon" and "Jebi" in (check or {}).get("label", ""):
        told = {"title": "Typhoon Jebi, 4 September 2018", "focus": "osaka"}
    return {
        "title": told.get("title", ""), "focus": told.get("focus", "osaka"), "epicentre": told.get("epicentre"),
        "epicentre_label": told.get("epicentre_label", ""),
        "hazard": hazard, "simulated": bool((check or {}).get("simulated", disaster.get("simulated", False))),
        "label": STEP.sub("", (check or {}).get("label", "")) or (disaster.get("id", "") if not check else ""),
        "step": min(number, total), "steps": max(total, 1), "at": (check or {}).get("at", 0),
        "wards": [{"zone": zone, "name": names.get(zone, zone), "city": place["city"],
                   "lat": place["at"][0], "lon": place["at"][1],
                   "state": shown.get(zone, {}).get("state", "quiet"),
                   "figures": (f"{_figure(shown[zone].get('official'))} · {_figure(shown[zone].get('measured'))}"
                               if zone in shown else "")}
                  for zone, place in sorted(places.items()) if place.get("at")],
        "ledger": {"disaster": disaster.get("id", ""), "signers": int(held.get("signers", 0)),
                   "attested": bool(held.get("attested")), "created": int(held.get("created", 0)),
                   "released": int(held.get("released", 0)), "amount": float(held.get("amount", 0))},
    }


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


def _born(disaster: Mapping[str, Any]) -> float:
    """When the disaster was started, by the application's clock where its name carries it
    (TY-SIM-1796972307): the database may run on another machine whose clock differs, and a
    disaster wrongly taken for newer than the latest reading would hide that reading."""
    stamp = str(disaster["id"]).rsplit("-", 1)[-1]
    return float(stamp) if stamp.isdigit() and len(stamp) >= 9 else disaster["created_at"].timestamp()


def view(rules: Mapping[str, Any], checks: Sequence[Mapping[str, Any]],
         signers_of: Any, since: float = 0) -> Dict[str, Any]:
    """Everything the live fragment shows. The map follows whichever is newer: the watch's latest
    reading, or the latest disaster on record (one injected by hand has no reading)."""
    names = {z["zone_code"]: z["name"] for z in db.query("SELECT zone_code, name FROM zones")}
    disaster = db.one("SELECT * FROM disasters ORDER BY created_at DESC LIMIT 1")
    check = checks[-1] if checks else None
    born = _born(disaster) if disaster else 0
    if disaster and born < since:         # left by an earlier session: the page opens on a calm map,
        disaster, born = None, 0          # not on a disaster nobody started
    if check and disaster and check.get("disaster") != disaster["id"] and born > check["at"]:
        check = None                      # a disaster started after the reading: the map shows it
    quiet = bool(check) and not check.get("disaster")   # a reading that attested nothing: nothing on the ledger for it
    on_ledger = None if quiet else disaster
    if check and check.get("disaster"):   # the reading's own disaster, or nothing while it is being written:
        on_ledger = db.one("SELECT * FROM disasters WHERE id = %s", (check["disaster"],))   # never an earlier one
    if quiet:   # unless its wards are already followed by a disaster: then that one is what the ledger holds
        named = NAMED.search(" ".join([check.get("outcome", "")] + [z.get("verdict", "") for z in check["zones"].values()]))
        on_ledger = db.one("SELECT * FROM disasters WHERE id = %s", (named.group(0),)) if named else None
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
        steps.insert(0, dict(c, when=time.strftime("%H:%M:%S", time.gmtime(c["at"] + 9 * 3600))))
        if c.get("label", "").startswith("1/") or len(steps) == 8:
            break
    held = ledger(on_ledger, signers_of(on_ledger["id"]) if on_ledger else 0)
    return {"hazard": hazard, "columns": columns, "check": check, "steps": steps,
            "paid": sorted(names.get(z, z) for z, s in shown.items() if s["state"] == "paid"),
            "ledger": held, "latest": disaster, "shown": shown, "names": names,
            "scene": scene(rules, names, shown, check, hazard, held)}

"""The typhoon watch: is there a typhoon now, on these wards?

Nobody presses a button. At a fixed interval the watch reads the two signals of
app/oracle/sources.py at the same moment:

    official   the latest analysis of the country's agency puts the ward inside the storm area
    wind       wellbian measures that wind in the city right now

Both must reach the trigger, in the same reading, for a ward to be put to the committee. Each
reading carries its own time and a source that is too old is not read, so a typhoon that was
there three hours ago pays nothing: the question is asked about now, each time.

What the watch does with a positive reading is the ordinary path, with nothing simulated: the
three agents, two signatures enforced by the ledger, then the escrows from the attestation.
The watch holds no key and decides nothing; it only asks the committee at the right moment.
A ward already inside a running typhoon is not attested a second time: what follows for it is
the review cycle (app/oracle/review.py), not a new disaster. When a later reading finds the
typhoon stronger there, the watch asks for the one review the rules allow ahead of the rhythm
(`oracle.review.early_rise`): from the two instruments only, one tier at most.

There is no typhoon over Japan in December, so the demo can play one: `STEPS` is an approaching
typhoon told in four readings. The simulated readings are not numbers injected into the agents:
they are answers shaped like the ones the agency and wellbian serve, given to the same parsers
through a local transport, so everything from the parsing on is the real code. A disaster
attested from them is marked simulated, on the ledger too.

The demo can also replay a real one: `replay_jebi` reads Typhoon Jebi of 4 September 2018 from
the agency's best track and the wind Kansai airport reported that morning (app/oracle/besttrack.py),
at the times they were made.

Run it: set WATCH_EVERY_SECONDS in .env (not below `oracle.watch.min_seconds`). Without it the
watch only runs when asked from the dashboard.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx

from app import db
from app.config import get_settings
from app.oracle import besttrack, fusion, official, review, sources
from app.rules import engine as rules_engine

log = logging.getLogger("watch")
_checks: Deque[Dict[str, Any]] = deque(maxlen=12)  # the last readings, newest last, for the dashboard
_lock = threading.Lock()                           # one reading at a time: two would attest the same typhoon twice

Attest = Callable[[str, str, Mapping[str, Mapping[str, float]], Mapping[str, Any], bool], Dict[str, Any]]
# (disaster, the instruments' readings for its wards, their basis, rules) -> what a review made of them, or None
Rise = Callable[[str, Mapping[str, Mapping[str, float]], Mapping[str, Any], Mapping[str, Any]], Optional[Dict[str, Any]]]


def hazard(rules: Mapping[str, Any]) -> str:
    return str(rules.get("oracle", {}).get("watch", {}).get("hazard", "typhoon"))


def interval(rules: Mapping[str, Any]) -> int:
    """Seconds between two readings, 0 when the watch is not switched on."""
    try:
        asked = int(os.environ.get("WATCH_EVERY_SECONDS", "0") or 0)
    except ValueError:
        return 0
    return max(asked, int(rules.get("oracle", {}).get("watch", {}).get("min_seconds", 60))) if asked > 0 else 0


_halt = threading.Event()


def halt(on: bool = True) -> None:
    """Ask the play in progress to stop at its next pause (on), or let plays run again (off)."""
    _halt.set() if on else _halt.clear()


def _own_run(running: Optional[Callable[[str, Mapping[str, Any]], Mapping[str, str]]]):
    """What a play takes as already followed: only the disasters it started itself. An earlier
    play of the same disaster is still open for reviews for an hour, and would otherwise keep
    its wards, so that a second play showed nothing new. The ledger still knows what each
    household holds: a ward paid twice receives the difference, not the amount again."""
    if running is not None:
        return running
    since = int(time.time())

    def mine(hazard_name: str, rules: Mapping[str, Any]) -> Dict[str, str]:
        out = {}
        for zone, disaster_id in running_zones(hazard_name, rules).items():
            stamp = disaster_id.rsplit("-", 1)[-1]
            if stamp.isdigit() and int(stamp) >= since:
                out[zone] = disaster_id
        return out
    return mine


def checks() -> List[Dict[str, Any]]:
    return list(_checks)


def running_zones(hazard_name: str, rules: Mapping[str, Any]) -> Dict[str, str]:
    """zone -> the disaster of this hazard that already pays it and still accepts reviews."""
    window = review.seconds(rules["oracle"]["review"]["close_after"], rules)
    rows = db.query(
        "SELECT z.zone_code, d.id FROM zone_scores z JOIN disasters d ON d.id = z.disaster_id "
        "WHERE d.hazard = %s AND z.tier >= 1 AND d.created_at > now() - make_interval(secs => %s) "
        "ORDER BY d.created_at", (hazard_name, window))
    return {r["zone_code"]: r["id"] for r in rows}


# What a reading says of a ward, per hazard: no first signal, no second signal, neither reaches the
# trigger, only the second does, only the first does, both do. And how its two figures are shown.
WORDS: Dict[str, Dict[str, Any]] = {
    "typhoon": {"no_primary": "no official reading", "no_confirm": "no current wind reading", "neither": "no typhoon",
                "confirm_only": "wind without a typhoon bulletin: not paid",
                "primary_only": "inside the bulletin's storm area, the wind is not there yet: not paid",
                "go": "typhoon here now"},
    "earthquake": {"no_primary": "no intensity from the agency", "no_confirm": "no answer from the USGS",
                   "neither": "no strong earthquake",
                   "confirm_only": "an earthquake in the catalogue, no strong intensity observed here: not paid",
                   "primary_only": "intensity reported by the agency, the USGS has no such earthquake: not paid",
                   "go": "earthquake here now",
                   "columns": ("Observed by the agency (intensity)", "Confirmed by the USGS (intensity)"),
                   "figures": ("observed", "confirmed", "earthquake")},
    "flood": {"no_primary": "no rain reading, or no answer on the warning", "no_confirm": "no station record",
              "neither": "no flood", "confirm_only": "rain without the agency's heavy rain warning: not paid",
              "primary_only": "a warning and rain in the consensus, the station saw none: not paid",
              "go": "flood here now", "columns": ("Rain of the day (mm)", "Station reports that saw rain"),
              "figures": ("consensus", "reports", "warning")},
    "heatwave": {"no_primary": "no consensus reading", "no_confirm": "no station record", "neither": "no heatwave",
                 "confirm_only": "the station recorded the heat, the consensus does not show it now: not paid",
                 "primary_only": "the consensus shows the heat, the station did not record it: not paid",
                 "go": "heatwave here now", "columns": ("Consensus now (WBGT)", "Station today (WBGT)"),
                 "figures": ("consensus", "station", "")},
}


def words(hazard_name: str) -> Dict[str, Any]:
    return WORDS.get(hazard_name, WORDS["typhoon"])


def decide(readings: Mapping[str, Mapping[str, float]], skip: Mapping[str, str] = {},
           hazard_name: str = "typhoon") -> Tuple[List[str], Dict[str, str]]:
    """Pure. The wards to put to the committee, and for every other ward why not.

    A ward goes only when both signals reach the trigger in this reading. The others are left
    out of the attestation altogether: an agent refuses a whole attestation when its own source
    does not support one of the wards it would pay.
    """
    say = words(hazard_name)
    go, why = [], {}
    zones = sorted(set(readings.get("primary", {})) | set(readings.get("confirm", {})))
    for zone in zones:
        first, second = readings.get("primary", {}).get(zone), readings.get("confirm", {}).get(zone)
        if zone in skip:
            why[zone] = f"already in {skip[zone]}: followed by its reviews"
        elif first is None:
            why[zone] = say["no_primary"]
        elif second is None:
            why[zone] = say["no_confirm"]
        elif first < fusion.TRIGGER and second < fusion.TRIGGER:
            why[zone] = say["neither"]
        elif first < fusion.TRIGGER:
            why[zone] = say["confirm_only"]
        elif second < fusion.TRIGGER:
            why[zone] = say["primary_only"]
        else:
            go.append(zone)
    return go, why


def _shown(hazard_name: str, figures: Mapping[str, Any]) -> Dict[str, Any]:
    """A ward's figures under the three names the dashboard's table reads (official, measured,
    bulletin), for a hazard whose reading names them otherwise."""
    names = words(hazard_name).get("figures")
    if not names:
        return dict(figures)
    out = dict(figures)
    for shown, name in zip(("official", "measured", "bulletin"), names):
        if name and name in figures:
            out[shown] = figures[name]
    return out


def _review_if_stronger(disaster_id: str, readings: Mapping[str, Mapping[str, float]],
                        basis: Mapping[str, Any], rules: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The typhoon got stronger on wards it already pays: ask the committee for a review, if
    the rules would let one raise a tier now. The watch only asks. Whether this review may come
    ahead of the rhythm, and what it raises, is decided again by every agent before it signs
    (review.is_early, review.decide_early)."""
    from app.oracle import attest, cycle

    disaster = db.one("SELECT attestation_hash FROM disasters WHERE id = %s", (disaster_id,))
    if disaster is None or not disaster["attestation_hash"] or cycle.pending_hold(disaster_id):
        return None
    latest = attest.read_attestation(disaster["attestation_hash"])
    weights = rules["oracle"]["revision_weights"]
    if review.early_rise(rules) and latest["revision"] == 1:
        expected = review.decide_early(latest["scores"], readings, weights, rules)
    else:
        return None   # after the first review the rhythm applies, and ground reports open the reviews
    if expected.outcome != review.TOP_UP:
        return None
    return cycle.run_review(disaster_id, readings, basis=basis)


def _attest_and_pay(disaster_id: str, hazard_name: str, readings: Mapping[str, Mapping[str, float]],
                    basis: Mapping[str, Any], simulated: bool) -> Dict[str, Any]:
    from app.disburse import engine   # the ledger is needed only when there is something to attest
    from app.oracle import attest

    settings = get_settings()
    rules = rules_engine.load_rules(settings.rules_path)
    out = attest.attest(disaster_id, hazard_name, readings, rules["hazards"][hazard_name]["weights"],
                        rules_engine.rules_hash(settings.rules_path), simulated=simulated, basis=basis)
    if out["attested"]:
        out["summary"] = engine.run_from_attestation(out["hash"])
    return out


def tick(rules: Mapping[str, Any], client: Optional[httpx.Client] = None,
         official_client: Optional[httpx.Client] = None, now: Optional[float] = None, simulated: bool = False,
         label: str = "", attest: Optional[Attest] = None,
         running: Optional[Callable[[str, Mapping[str, Any]], Mapping[str, str]]] = None,
         official_feed: Optional[official.Feed] = None, rise: Optional[Rise] = None,
         hazard_name: Optional[str] = None) -> Dict[str, Any]:
    """One reading of the two signals, and what came of it. Never raises: a watch that stops
    at the first provider error would miss the typhoon. hazard_name: another hazard of the rules
    than the one the watch follows by itself, for the played demonstrations."""
    now = time.time() if now is None else float(now)
    name = hazard_name or hazard(rules)
    check: Dict[str, Any] = {"at": int(now), "simulated": simulated, "label": label, "zones": {}, "notes": [],
                             "disaster": "", "outcome": "", "hazard": name,
                             "columns": list(words(name).get("columns", ()))}
    with _lock:
        try:
            read = sources.evidence(name, sorted(sources.coverage(rules)), rules, client, official_client, now, official_feed)
            check["notes"] = read["notes"]
            skip = dict((running or running_zones)(name, rules))
            go, why = decide(read["readings"], skip, name)
            for zone, figures in sorted(read["detail"].items()):
                check["zones"][zone] = {**_shown(name, figures),
                                        "verdict": words(name)["go"] if zone in go else why.get(zone, "not read")}
            # Wards a running typhoon already pays: has it got stronger there? One review per
            # disaster, with the instruments' readings of its wards and nothing else.
            raised: List[str] = []
            for disaster_id in sorted(set(skip.values())):
                wards = [z for z in skip if skip[z] == disaster_id]
                now_read = {role: {z: read["readings"][role][z] for z in wards if z in read["readings"].get(role, {})}
                            for role in review.INSTRUMENTS}
                if not all(now_read.values()):
                    continue
                try:
                    out = (rise or _review_if_stronger)(disaster_id, now_read, read["basis"], rules)
                except Exception as exc:   # one disaster that cannot be reviewed does not stop the reading
                    log.exception("review of %s could not be asked", disaster_id)
                    check["notes"] = list(check["notes"]) + [f"{disaster_id}: no review asked ({type(exc).__name__})"]
                    continue
                if out and out.get("attested") and out.get("raised"):
                    summary = out.get("summary") or {}
                    for zone, (before, after) in sorted(out["raised"].items()):
                        if zone in check["zones"]:
                            check["zones"][zone]["verdict"] = f"stronger now: tier {before} to {after} in {disaster_id}"
                    raised.append(f"{disaster_id} raised to a higher tier in {len(out['raised'])} wards by "
                                  f"{', '.join(out.get('signers', []))}"
                                  + (f"; {summary['created']} escrows created" if "created" in summary else ""))
                elif out and not out.get("attested"):
                    raised.append(f"{disaster_id}: no review, {out.get('reason') or 'refused by the agents'}")
            if raised:
                check["outcome"], check["disaster"] = "; ".join(raised), ""
            if not go:
                check["outcome"] = check["outcome"] or "nothing to attest"
            else:
                readings = {role: {z: v for z, v in values.items() if z in go}
                            for role, values in read["readings"].items()}
                prefix = rules["hazards"][name]["prefix"]
                check["disaster"] = f"{prefix}-{'SIM' if simulated else 'LIVE'}-{int(time.time())}"
                # Shown before the ledger is asked: signing and paying take a while, and a
                # dashboard that waits for them jumps from nothing to the attestation.
                check["outcome"] = "two signals agree: the agents are asked to sign"
                _checks.append(check)
                out = (attest or _attest_and_pay)(check["disaster"], name, readings, read["basis"], simulated)
                if out.get("attested"):
                    summary = out.get("summary") or {}
                    check["outcome"] = (f"attested by {', '.join(out.get('signers', []))}"
                                        + (f"; {summary['created']} escrows created" if "created" in summary else ""))
                else:
                    check["outcome"] = f"no attestation: {out.get('reason', 'refused')}"
        except (sources.SourceNotReady, official.OfficialNotReady) as exc:
            check["outcome"] = f"no reading: {exc}"
        except Exception as exc:  # details stay in the server log
            log.exception("watch reading failed")
            check["outcome"] = f"failed: {type(exc).__name__}"
        if not any(c is check for c in _checks):
            _checks.append(check)
    return check


def run_forever() -> None:
    """The loop the web app starts. It reads the interval again at every turn, so the watch can
    be switched on or off in .env between two readings of a long-running process."""
    while True:
        try:
            rules = rules_engine.load_rules(get_settings().rules_path)
            every = interval(rules)
            if every and sources.configured():
                tick(rules)
        except Exception:
            log.exception("watch turn failed")
            every = 0
        time.sleep(every or 30)


# ------------------------------------------------------------------ a typhoon played for the demo
# Each step: what the agency's analysis says and what wellbian measures in Osaka, at one reading.
# km: how far south-south-west of Osaka Bay the centre is. age: minutes since the analysis.
STEPS: List[Dict[str, Any]] = [
    {"label": "The typhoon is 600 km away: Osaka is outside its gale area, the air is calm",
     "km": 600, "age": 20, "wind": 6.0},
    {"label": "The analysis puts Osaka inside the storm area, but the wind has not arrived",
     "km": 90, "age": 25, "wind": 14.0},
    {"label": "Strong wind in Osaka, and the only analysis is five hours old: the bulletin is not current",
     "km": 60, "age": 300, "wind": 36.0},
    {"label": "Landfall: a fresh analysis puts Osaka inside the storm area and the wind is measured there",
     "km": 60, "age": 15, "wind": 38.0},
]
SIM_STORM = {"id": "TC2699", "name": "SIMULATED", "max_wind": 45.0, "storm_km": 150, "gale_km": 400}
BAY = (34.65, 135.46)   # Osaka Bay: the simulated centre moves along a line that passes 40 km west of it


def _centre(km: float) -> Tuple[float, float]:
    """A point `km` kilometres south-south-west of Osaka Bay."""
    bearing = math.radians(200)
    lat = BAY[0] + km * math.cos(bearing) / 111.2
    return round(lat, 2), round(BAY[1] + km * math.sin(bearing) / (111.2 * math.cos(math.radians(lat))), 2)


def _wellbian(wind: float, day_max: float, now: float, temp: float = 24.0, humi: float = 90, tmax: float = 26,
              humidity_mean: float = 88, rain: float = 0.0, rain_reports: int = 0,
              places: Optional[Mapping[str, Mapping[str, Any]]] = None) -> httpx.Client:
    """A transport that answers like wellbian: in Osaka `wind` now and `day_max` the strongest of
    the day at its station, `temp` and `humi` now and `tmax` and `humidity_mean` at the station,
    `rain` mm since the start of the day and `rain_reports` station reports that saw it. Any
    other city is calm, mild and dry. With `places`, a replay: the figures of each city (by its
    name) and of each station (by its code), and nothing else."""
    as_of = datetime.fromtimestamp(now - 120, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    today = datetime.fromtimestamp(now + 9 * 3600, timezone.utc).strftime("%Y-%m-%d")  # the station's day is local

    def provider(request: httpx.Request) -> httpx.Response:
        path, city = request.url.path, request.url.params.get("city", "")
        osaka = city == "osaka"
        here = float(wind) if osaka else 4.0
        values = {"temp": float(temp) if osaka else 24.0, "humi": humi if osaka else 60, "wind": here, "precip": 0}
        if places is not None:   # a replay: each city and each station answers with its own record
            seen = places.get(city, {})
            values = {"temp": float(seen.get("temp", 24.0)), "humi": seen.get("humi", 60), "wind": 4.0, "precip": 0}
        if path == "/api/v1/index":
            return httpx.Response(200, json={"runId": "run_simulated", "asOf": as_of, "cities": [{"city": city, "index": values}]})
        if path == "/api/v1/sub/live":
            return httpx.Response(200, json={
                "asOf": as_of, "index": {"runId": "run_simulated", "values": values},
                "verdictOracle": {"verdict": "verified", "byMetricVerdict": {"temp": "verified", "wind": "verified", "rain": "verified"}},
                "todayAccumulated": {"date": today, "wind": here, "precip": float(places.get(city, {}).get("rain", 0.0))
                                     if places is not None else float(rain) if osaka else 0.0}})
        if path == "/api/v1/sub/history":
            day = request.url.params.get("from", "")
            return httpx.Response(200, json={"from": day, "to": day, "rows": [{"date": day, "hours": 24, "precipSum": 0.0}]})
        if path == "/api/v1/agent/oracle":
            return httpx.Response(200, json={"asOf": as_of, "verdict": "verified", "index": values})
        if path.startswith("/api/v1/station/"):
            parts = path.split("/")[4:]
            if len(parts) == 1:
                return httpx.Response(200, json={"station": {"icao": parts[0]}, "stationToday": today})
            if places is not None:
                seen = places.get(parts[0], {})
                return httpx.Response(200, json={"date": parts[1], "revision": "replayed", "values": {
                    "tmax": seen.get("tmax", 26), "humidityMean": seen.get("humidity", 60), "windMean": 3.0, "windMax": 6.0,
                    "precipObservedCount": int(seen.get("reports", 0))}})
            bay = parts[0] == "RJBB"
            top = float(day_max) if bay else 6.0
            return httpx.Response(200, json={"date": parts[1], "revision": "simulated", "values": {
                "tmax": tmax if bay else 26, "humidityMean": humidity_mean if bay else 60, "windMean": top / 2, "windMax": top,
                "precipObservedCount": int(rain_reports) if bay else 0}})
        return httpx.Response(404, json={})

    return httpx.Client(base_url="https://wellbian.simulated", transport=httpx.MockTransport(provider))


def simulated_clients(step: Mapping[str, Any], now: float) -> Tuple[httpx.Client, httpx.Client]:
    """Transports that answer like wellbian and like the JMA for one step of the simulated
    typhoon. Only Osaka is under it: any other city is calm."""
    lat, lon = _centre(float(step["km"]))
    issued = datetime.fromtimestamp(now - float(step["age"]) * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def agency(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/targetTc.json"):
            return httpx.Response(200, json=[{"tropicalCyclone": SIM_STORM["id"]}])
        if request.url.path.endswith(f"/{SIM_STORM['id']}/specifications.json"):
            return httpx.Response(200, json=[
                {"name": {"en": SIM_STORM["name"]}},
                {"part": {"en": "Analysis"}, "validtime": {"UTC": issued}, "position": {"deg": [lat, lon]},
                 "maximumWind": {"sustained": {"m/s": str(SIM_STORM["max_wind"])}},
                 "stormWarning": [{"range": {"km": str(SIM_STORM["storm_km"])}}],
                 "galeWarning": [{"range": {"km": str(SIM_STORM["gale_km"])}}]}])
        return httpx.Response(404, json={})

    return (_wellbian(float(step["wind"]), float(step["wind"]) + 3, now),
            httpx.Client(base_url="https://jma.simulated", transport=httpx.MockTransport(agency)))


def play(rules: Mapping[str, Any], pause: float = 6.0, attest: Optional[Attest] = None,
         running: Optional[Callable[[str, Mapping[str, Any]], Mapping[str, str]]] = None) -> List[Dict[str, Any]]:
    """Play the approaching typhoon: one reading per step, the real path at the last one."""
    running = _own_run(running)
    out = []
    for number, step in enumerate(STEPS, 1):
        now = time.time()
        client, official_client = simulated_clients(step, now)
        try:
            out.append(tick(rules, client, official_client, now, simulated=True,
                            label=f"{number}/{len(STEPS)} {step['label']}", attest=attest, running=running))
        finally:
            client.close()
            official_client.close()
        if number < len(STEPS):
            if _halt.wait(pause):   # another play was asked: this one stops between two readings
                break
    return out


def replay_jebi(rules: Mapping[str, Any], pause: float = 6.0, attest: Optional[Attest] = None,
                running: Optional[Callable[[str, Mapping[str, Any]], Mapping[str, str]]] = None,
                rise: Optional[Rise] = None) -> List[Dict[str, Any]]:
    """Replay Typhoon Jebi, 4 September 2018, through the watch: one reading at each wind report
    of Kansai airport, the clock set to that report's time. The official signal is the latest
    analysis of the agency's best track at that time; the wind is the airport's, served in
    wellbian's shape. Staleness is judged at the time of the reading, as it would have been."""
    running = _own_run(running)
    track, reports = besttrack.jebi()
    known = besttrack.feed(track)
    out, top = [], 0.0
    for number, (at, wind, _gust) in enumerate(reports, 1):
        top = max(top, wind)
        local = datetime.fromtimestamp(at + 9 * 3600, timezone.utc).strftime("%-d %b %Y %H:%M")
        client = _wellbian(wind, top, at)
        try:
            check = tick(rules, client, None, at, simulated=True,
                         label=f"{number}/{len(reports)} Jebi, {local} in Osaka: Kansai airport reports {wind:g} m/s",
                         attest=attest, running=running, official_feed=known, rise=rise)
        finally:
            client.close()
        check["replayed"], check["at"] = at, int(time.time())  # shown at the time it was played
        out.append(check)
        if number < len(reports):
            if _halt.wait(pause):   # another play was asked: this one stops between two readings
                break
    return out


# ---------------------------------------------------------------- the other hazards: replays of real disasters
# Each is a disaster its country remembers, read where it reached a registered ward, with the
# figures two sources published: the weather service or a reanalysis, and the airport station. The clock of a reading is today's; its label gives the real date and hour.
# Sources of the figures: docs/DECISIONS.md, section 21.
OSAKA_WARDS = ("2710400", "2710700", "2710800", "2711300", "2712500")   # the agency's codes of the five wards on the bay
KOTO = "1310800"
TOHOKU = {"cod": "+38.1+142.9-24000/", "mag": "9.0", "maxi": "7", "intensity": {"13": {KOTO: "5+"}, "27": {c: "3" for c in OSAKA_WARDS}},
          "usgs": {"id": "official20110311054624120_30", "mag": 9.1, "at": [142.373, 38.297, 29], "seconds_after": 6}}
PLAYS: Dict[str, List[Dict[str, Any]]] = {
    "earthquake": [   # Great East Japan Earthquake, 11 March 2011, 14:46 in Japan
        {"label": "11 March 2011, 14:45 in Japan: neither agency lists an earthquake", "jma": False, "usgs": False},
        {"label": "14:46, magnitude 9.0 off Sanriku: the agency observes 5 upper in Koto, Tokyo, and 3 in the Osaka wards. "
                  "Read before the USGS has it: one agency alone", "jma": True, "usgs": False},
        {"label": "The USGS locates the same earthquake (M 9.1, 48 km and 6 s from the agency's): Koto is confirmed at "
                  "5 upper, Osaka at 3 stays under the trigger", "jma": True, "usgs": True},
    ],
    "flood": [        # Sylhet, Bangladesh, June 2022: the worst floods there in over a century
        {"label": "Sylhet, Bangladesh, 17 June 2022: 67 mm in the 24 hours to 06:00 at the weather service's gauge; the "
                  "reanalysis has rain in 24 of 24 hours",
         "places": {"sylhet": {"rain": 67.0}, "VGSY": {"reports": 24}}, "warning": {}},
        {"label": "18 June 2022: 109 mm in the 24 hours to 06:00, rain in 24 of 24 hours. Under the trigger of 150 mm in a day",
         "places": {"sylhet": {"rain": 109.0}, "VGSY": {"reports": 24}}, "warning": {}},
        {"label": "19 June 2022: 304 mm in the 24 hours to 06:00 at Sylhet, rain in 24 of 24 hours of the reanalysis",
         "places": {"sylhet": {"rain": 304.0}, "VGSY": {"reports": 24}}, "warning": {}},
    ],
    "heatwave": [     # Paris, 25 July 2019: the day the city set its record of 42.6 degrees
        {"label": "Paris, 25 July 2019, 06:00: 23.8 degrees at 62 % in the city; Orly airport has recorded 31 at most "
                  "since midnight",
         "places": {"paris": {"temp": 23.8, "humi": 62}, "LFPO": {"tmax": 31, "humidity": 49.1}}},
        {"label": "11:00: 36.4 degrees at 32 % in the city, Orly has recorded 34",
         "places": {"paris": {"temp": 36.4, "humi": 32}, "LFPO": {"tmax": 34, "humidity": 49.3}}},
        {"label": "16:00: 40.5 degrees at 16 % in the city, Orly has recorded 42. Paris reached 42.6 that day, its record",
         "places": {"paris": {"temp": 40.5, "humi": 16}, "LFPO": {"tmax": 42, "humidity": 41.3}}},
    ],
}
# What the dashboard's scene needs to know of each replay: its name, the city to look at, and
# for the earthquake where it started (longitude, latitude).
SCENES: Dict[str, Dict[str, Any]] = {
    "earthquake": {"title": "Great East Japan Earthquake, 11 March 2011", "focus": "tokyo",
                   "epicentre": [142.86, 38.1033], "epicentre_label": "epicentre off Sanriku, 390 km to the north-east"},
    "flood": {"title": "Sylhet floods, Bangladesh, June 2022", "focus": "sylhet"},
    "heatwave": {"title": "European heatwave, Paris, 25 July 2019", "focus": "paris"},
}
RAIN_KINDS = {"advisory": [{"code": official.RAIN_ADVISORY, "status": "発表"}],
              "warning": [{"code": official.RAIN_WARNING, "status": "発表"}],
              "none": [{"status": "発表警報・注意報はなし"}]}


def _seismic_clients(step: Mapping[str, Any], now: float) -> Tuple[httpx.Client, httpx.Client]:
    """Transports that answer like the JMA's list of earthquakes and like the USGS catalogue, with
    the Great East Japan Earthquake as the two agencies published it, five minutes ago."""
    at = datetime.fromtimestamp(now - 300, timezone(timedelta(hours=9)))
    eid = at.strftime("%Y%m%d%H%M%S")
    report = {"ctt": eid, "eid": eid, "ttl": "震源・震度情報", "at": at.isoformat(timespec="seconds"), "anm": "三陸沖",
              "cod": TOHOKU["cod"], "mag": TOHOKU["mag"], "maxi": TOHOKU["maxi"], "int": [
                  {"code": prefecture, "maxi": max(cities.values()), "city": [{"code": c, "maxi": i} for c, i in cities.items()]}
                  for prefecture, cities in TOHOKU["intensity"].items()]}
    there = TOHOKU["usgs"]
    feature = {"type": "Feature", "id": there["id"], "geometry": {"type": "Point", "coordinates": there["at"]},
               "properties": {"mag": there["mag"], "time": int((now - 300 + there["seconds_after"]) * 1000)}}

    def agency(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/quake/data/list.json"):
            return httpx.Response(404)
        return httpx.Response(200, json=[report] if step["jma"] else [])

    def catalogue(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"type": "FeatureCollection", "features": [feature] if step["usgs"] else []})

    return (httpx.Client(base_url="https://jma.simulated", transport=httpx.MockTransport(agency)),
            httpx.Client(base_url="https://usgs.simulated", transport=httpx.MockTransport(catalogue)))


def _warning_client(levels: Mapping[str, str]) -> httpx.Client:
    """A transport that answers like the JMA's warnings: for each prefecture office, the level of
    heavy rain warning of its registered municipality ('none', 'advisory' or 'warning')."""
    def agency(request: httpx.Request) -> httpx.Response:
        prefecture = request.url.path.rsplit("/", 1)[-1][:6]
        area = {"270000": "2710000", "130000": KOTO}.get(prefecture)
        if area is None or "/warning/data/r8/" not in request.url.path:
            return httpx.Response(404)
        kinds = RAIN_KINDS[levels.get(prefecture, "none")]
        return httpx.Response(200, json=[{"reportDatetime": "replayed", "dataTypeCode": official.RAIN_PRODUCT,
                                          "warning": {"class20Items": [{"areaCode": area, "kinds": kinds}]}}])
    return httpx.Client(base_url="https://jma.simulated", transport=httpx.MockTransport(agency))


def played_clients(hazard_name: str, step: Mapping[str, Any], now: float) -> Tuple[httpx.Client, Optional[httpx.Client]]:
    """The two transports of one step of a played hazard, in the order sources.evidence takes them."""
    if hazard_name == "earthquake":
        return _seismic_clients(step, now)
    if hazard_name == "flood":
        return _wellbian(5.0, 9.0, now, places=step["places"]), _warning_client(step["warning"])
    if hazard_name == "heatwave":
        return _wellbian(3.0, 6.0, now, places=step["places"]), None
    raise ValueError(f"no played demonstration for {hazard_name}")


def replay_rules(rules: Mapping[str, Any], cities: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """The rules with the wards of the replays added to those the instruments stand for. Only a
    replay reads with these: a live reading asks wellbian for the wards of `zones` and no other.
    cities: keep only the wards of these cities, so that a replay reads the place it is about and
    gives no figure to any other."""
    out = dict(rules)
    out["oracle"] = dict(rules["oracle"])
    instruments = dict(out["oracle"].get("instruments", {}))
    instruments["zones"] = {**(instruments.get("zones") or {}), **(instruments.get("replay_zones") or {})}
    if cities is not None:
        instruments["zones"] = {z: place for z, place in instruments["zones"].items() if place["city"] in cities}
    out["oracle"]["instruments"] = instruments
    return out


def play_hazard(rules: Mapping[str, Any], hazard_name: str, pause: float = 6.0, attest: Optional[Attest] = None,
                running: Optional[Callable[[str, Mapping[str, Any]], Mapping[str, str]]] = None,
                rise: Optional[Rise] = None) -> List[Dict[str, Any]]:
    """Replay a real earthquake, flood or heatwave through the watch: one reading per step, and
    the real path as soon as both signals agree. The typhoon has its own (play, replay_jebi)."""
    running = _own_run(running)
    steps = PLAYS[hazard_name]
    if "places" in steps[0]:
        rules = replay_rules(rules, [name for name in steps[0]["places"] if name.islower()])
    # The day's rain is served to a subscription token only, and sources.evidence picks the call
    # from the credential: the simulated provider is asked as a subscriber, whatever .env holds.
    token = os.environ.get("WELLBIAN_API_KEY")
    out = []
    try:
        if hazard_name == "flood":
            os.environ["WELLBIAN_API_KEY"] = "wdm_sub_simulated"
        for number, step in enumerate(steps, 1):
            now = time.time()
            client, official_client = played_clients(hazard_name, step, now)
            try:
                out.append(tick(rules, client, official_client, now, simulated=True,
                                label=f"{number}/{len(steps)} {step['label']}", attest=attest, running=running,
                                hazard_name=hazard_name, rise=rise))
            finally:
                client.close()
                if official_client is not None:
                    official_client.close()
            if number < len(steps):
                if _halt.wait(pause):   # another play was asked: this one stops between two readings
                    break
    finally:
        if hazard_name == "flood":
            if token is None:
                os.environ.pop("WELLBIAN_API_KEY", None)
            else:
                os.environ["WELLBIAN_API_KEY"] = token
    return out

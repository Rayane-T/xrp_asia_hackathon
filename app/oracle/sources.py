"""Outside data: the one place where an instrument provider and an official source plug in.

The instrument provider is wellbian (Wellbian Labs, "Weather Data Market", https://weathermarket.io/docs).
It serves weather for a catalogue of cities, each tied to one airport station. Its cities are
not the registry's zones, so only what rules.yaml declares can be read:

    hazards.<hazard>.instrument     which measure answers this hazard: wind (typhoon), wbgt
                                    (heatwave) or rain (flood). A hazard without it cannot be read.
                                    shindo (earthquake) is not weather and not wellbian: it is read
                                    from two agencies, see app/oracle/seismic.py.
    hazards.<hazard>.official       true: the hazard also needs the country's official bulletin
    oracle.instruments.zones        zone -> {city, station, at}: the catalogue city and the ICAO
                                    station that stand for a zone, and where the zone is. A zone
                                    left out is not read. Several zones can share a city: the
                                    wards on Osaka Bay are all read as Osaka, station RJBB.
    oracle.instruments.max_age_minutes   a consensus older than this is not read
    oracle.instruments.rain_reports      station reports of precipitation it takes to confirm a day's rain

wellbian has two products: the consensus of its feeds for the city, right now (/api/v1/index
free, /api/v1/sub/live with a subscription token, /api/v1/agent/oracle with a metered key), and
the airport station's own record of the current local day (/api/v1/station/{icao}/{date}).
They are not independent: the station is one of the feeds behind the consensus.

A typhoon (official: true) is paid on two signals that must be true at the same moment, each
read by its own agent:

    primary   the official bulletin of the country's agency (app/oracle/official.py): the wind it
              gives the ward, from the position and the radii of its latest analysis. No active
              typhoon, or a ward outside its area, reads as 0. A bulletin that is too old, or an
              agency that does not answer, is an abstention.
    confirm   the wind wellbian measures now: the consensus, held down to what the station itself
              recorded today (the lower of the two). A consensus with no time or an old one, or a
              station with no record, is an abstention.

An agent signs only where its own source reaches the trigger (app/oracle/agents.py), so the two
agents together are an AND: a bulletin without wind pays nothing, and wind without a bulletin
pays nothing. A heatwave has no bulletin: its two roles are the two wellbian products.

A flood has no bulletin of a position either. It is read as the rain of one day, in mm, behind
the agency's warning:

    gate      where the country declares a warning source (oracle.warnings, Japan), the agency's
              heavy rain warning for the municipality (app/oracle/official.py). With no warning in
              force the first agent reads 0 whatever the rain, which stops the payout; an agency
              that does not answer is an abstention. An advisory is not a warning.
    primary   the rain the consensus added up over one station-local day, the wetter of two: the
              day in progress (todayAccumulated.precip of /api/v1/sub/live) and the day before
              (precipSum of /api/v1/sub/history). Only a subscription token is served them: the
              free consensus gives the rain now, and its licence forbids adding its answers up
              into a total. Without the token the flood is not read. Rain today that wellbian's
              own verdict on rain does not call verified is not read.
    confirm   the airport station's record of that same day. It carries no amount, only how many
              of its reports saw precipitation: enough of them and the station confirms the total,
              too few and it reads 0, which contradicts the consensus and stops the payout.

Each of the two days is a real total over 24 hours at most, and the two are never added: the
reading is not the rain of the last 24 hours, the measure of rules.yaml, but it never invents a
day wetter than one that happened. A storm that straddles midnight is undercounted.
The amount comes mostly from weather models, the station only says that it rained (the rain
gauges per ward that KWeather relays cover Korea only).

What the rest of the system expects from this module:

    {"primary": {zone: sub-score}, "confirm": {zone: sub-score}}

with sub-scores from 0 to 100 on the scales of rules.yaml. A zone a source has nothing for is
left out (an abstention), never given a zero. That mapping is what attest.attest() takes as
`readings`; the third role, "reports", comes from the field agents.
"""
from __future__ import annotations

import math
import os
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

import httpx

from app import config  # noqa: F401  (reads .env, so the settings below are there outside the web app too)
from app.oracle import fusion, official

PROVIDER = "wellbian"
ATTRIBUTION = ("Powered by Weather Data Market", "https://weathermarket.io")  # the licence asks for this credit
TIMEOUT = 10.0
MEASURES = ("wind", "wbgt", "rain", "shindo")   # shindo: not wellbian, see app/oracle/seismic.py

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
    if measure == "rain":   # rain has a verdict of its own: on a dry day it is seldom "verified", and 0 mm needs no voucher
        rain = _number(_day_so_far(row).get("precip"))
        vouched = ((row.get("verdictOracle") or {}).get("byMetricVerdict") or {}).get("rain", "verified")
        return rain if not rain or vouched == "verified" else None
    if measure == "wind":
        return _number(index.get("wind"))
    temperature, humidity = _number(index.get("temp")), _number(index.get("humi"))
    return None if temperature is None or humidity is None else wbgt(temperature, humidity)


def _day_so_far(row: Mapping[str, Any]) -> Mapping[str, Any]:
    """What /sub/live has added up since the start of the day in progress: {date, precip, wind}."""
    so_far = row.get("todayAccumulated")
    return so_far if isinstance(so_far, dict) else {}


def _day_before(client: httpx.Client, headers: Mapping[str, str], city: str, day: str) -> Tuple[str, Optional[float]]:
    """The station-local day before `day` and the rain the consensus added up over it, None when
    /sub/history has no row for it."""
    before = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    body = _get(client, "/api/v1/sub/history", {"city": city, "from": before, "to": before, "tz": "station"}, headers)
    rows = [r for r in body.get("rows") or [] if isinstance(r, dict) and r.get("date") == before]
    return before, _number(rows[0].get("precipSum")) if rows else None


def _consensus_run(body: Mapping[str, Any], city: str) -> str:
    """Which run of the consensus a reading came from: its id and time, for the signed basis."""
    index = _consensus_row(body, city).get("index")
    run = body.get("runId") or (index.get("runId") if isinstance(index, dict) else "") or ""
    return f"{city} {run} {body.get('asOf', '')}".strip()


def _station_value(record: Mapping[str, Any], measure: str) -> Optional[float]:
    """The measure from a station's day record: the strongest wind, the WBGT estimate at the
    day's highest temperature with its mean humidity, or for rain the number of reports that saw
    precipitation (the record has no amount). Field names as served, under `values`."""
    values = record.get("values")
    if not isinstance(values, dict):
        return None
    if measure == "rain":
        return _number(values.get("precipObservedCount"))
    if measure == "wind":
        return _number(values.get("windMax"))
    temperature, humidity = _number(values.get("tmax")), _number(values.get("humidityMean"))
    return None if temperature is None or humidity is None else wbgt(temperature, humidity)


def needs_official(hazard: str, rules: Mapping[str, Any]) -> bool:
    """True for a hazard that is paid only with the country's official bulletin (the typhoon)."""
    return bool(rules["hazards"].get(hazard, {}).get("official"))


def position(zone: str, rules: Mapping[str, Any]) -> Optional[Tuple[float, float]]:
    """Latitude and longitude of a zone, when rules.yaml gives them."""
    at = ((rules.get("oracle", {}).get("instruments", {}).get("zones", {}) or {}).get(zone) or {}).get("at")
    if isinstance(at, (list, tuple)) and len(at) == 2 and all(_number(v) is not None for v in at):
        return float(at[0]), float(at[1])
    return None


def max_age_seconds(rules: Mapping[str, Any]) -> int:
    return int(rules.get("oracle", {}).get("instruments", {}).get("max_age_minutes", 45)) * 60


def rain_reports(rules: Mapping[str, Any]) -> int:
    """How many of a station's reports must have seen precipitation for it to confirm a day's rain."""
    return int(rules.get("oracle", {}).get("instruments", {}).get("rain_reports", 2))


def _as_of(body: Mapping[str, Any]) -> Optional[int]:
    """When a consensus answer was computed, in Unix seconds, or None when it does not say."""
    value = body.get("asOf")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(parsed.timestamp()) if parsed.tzinfo else None


def _stamp(seconds: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def _wetter_day(client: httpx.Client, headers: Mapping[str, str], city: str, consensus: Mapping[str, Any],
                so_far: Optional[float], note: Any) -> Tuple[str, Optional[float]]:
    """(day, mm): the wetter of the day in progress and the day before. `so_far` is the rain of
    the day in progress, None when it is not vouched for: then nothing is read."""
    today = _day_so_far(_consensus_row(consensus, city)).get("date")
    today = today if isinstance(today, str) else ""
    if so_far is None or not today:
        return today, None
    try:
        before, rain = _day_before(client, headers, city, today)
    except (SourceNotReady, ValueError) as exc:
        note(f"the rain of the day before {today} could not be read for {city}: {exc}")
        return today, so_far
    return (before, rain) if rain is not None and rain > so_far else (today, so_far)


def _rain_gate(measured: Mapping[str, Any], rules: Mapping[str, Any], official_client: Optional[httpx.Client],
               note: Any) -> Dict[str, Tuple[Optional[str], str]]:
    """zone -> (level of the agency's heavy rain warning, what it was read from), for the zones
    whose country declares a warning source (oracle.warnings). The level is None when it could
    not be read. A zone whose country declares none is left out: its flood is read from the
    rain alone, as before."""
    declared = official.warning_config(rules)
    wanted = {zone: declared[official.country_of(zone)]["areas"].get(zone, "")
              for zone in measured if official.country_of(zone) in declared}
    if not wanted:
        return {}
    try:
        levels = official.rain_warnings([area for area in wanted.values() if area], official_client)
    except official.OfficialNotReady as exc:
        note(f"heavy rain warnings: {exc}")
        return {zone: (None, "") for zone in wanted}
    out: Dict[str, Tuple[Optional[str], str]] = {}
    for zone, area in wanted.items():
        if area in levels:
            out[zone] = levels[area]
        else:
            note(f"{zone}: the agency's warnings do not name its municipality ({area or 'no code in the rules'}): not read")
            out[zone] = (None, "")
    return out


def evidence(hazard: str, zones: Iterable[str], rules: Mapping[str, Any],
             client: Optional[httpx.Client] = None, official_client: Optional[httpx.Client] = None,
             now: Optional[float] = None, official_feed: Optional[official.Feed] = None,
             gdacs_client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    """Read the outside sources now for these zones, then ask GDACS whether it lists the same
    disaster (app/oracle/gdacs.py). What GDACS says is evidence and nothing more: it is signed
    with the first reading there is ('gdacs' in that role's basis) and returned under
    'corroboration', and it changes no reading. When it cannot be read, a note says so.

    gdacs_client: a transport for GDACS, given by the tests. A replay of the past (official_feed)
    and a reading made through transports of the caller's own (the simulated typhoon of the
    watch) do not ask it: GDACS is asked about what is really happening now."""
    now = time.time() if now is None else float(now)
    out = _evidence(hazard, zones, rules, client, official_client, now, official_feed)
    simulated = gdacs_client is None and (client is not None or official_client is not None)
    if official_feed is not None or simulated or not out["readings"]:
        return out   # an invented typhoon or a test is not something GDACS can have listed
    from app.oracle import gdacs  # local import: kept apart from the sources that decide
    places = {zone: at for zone in sorted(set(zones)) if (at := position(zone, rules)) is not None}
    try:
        found = gdacs.corroborate(hazard, places, rules, now, gdacs_client)
    except gdacs.NotRead as exc:
        out["notes"].append(f"corroboration: {exc}; the readings stand without it")
        return out
    if found is not None:
        out["corroboration"] = found
        role = "primary" if "primary" in out["basis"] else sorted(out["basis"])[0]
        out["basis"][role]["gdacs"] = {"asked": found["asked"], "events": found["events"]}
        for zone, ids in found["zones"].items():
            out["detail"].setdefault(zone, {})["gdacs"] = ", ".join(ids)
    return out


def _evidence(hazard: str, zones: Iterable[str], rules: Mapping[str, Any],
              client: Optional[httpx.Client] = None, official_client: Optional[httpx.Client] = None,
              now: Optional[float] = None, official_feed: Optional[official.Feed] = None) -> Dict[str, Any]:
    """Read the outside sources now for these zones.

    Returns {'readings', 'basis', 'notes', 'detail', 'at'}: the sub-scores of the two roles, for
    each role what its reading was made from (signed with it), what was set aside and why, the
    raw figures per zone for a person to read, and the time of the reading.

    client, official_client: transports for wellbian and for the agency, given by the tests and
    by the simulated typhoon of the watch. Without them the configured services are called.
    For an earthquake they are the transports of the two agencies: client the country's, which
    observes the intensity, official_client the USGS, which confirms the earthquake.
    """
    if measure_of(hazard, rules) == "shindo":   # an earthquake is not weather: two agencies, no wellbian
        from app.oracle import seismic  # local import: seismic imports this module
        return seismic.evidence(hazard, zones, rules, client, official_client, now)
    if client is None and not configured():
        raise SourceNotReady("wellbian is not configured: set WELLBIAN_API_URL in .env")
    measure = measure_of(hazard, rules)
    if not measure:
        raise SourceNotReady(f"wellbian has no measure for the hazard {hazard}")
    places = coverage(rules)
    asked = sorted(set(zones))
    covered = [z for z in asked if z in places]
    if not covered:
        raise SourceNotReady("wellbian covers none of these zones")
    now = time.time() if now is None else float(now)
    two_signals = needs_official(hazard, rules)
    limit = max_age_seconds(rules)
    path, headers = _consensus_call()
    if measure == "rain" and path != "/api/v1/sub/live":
        raise SourceNotReady("wellbian serves the day's rain only to a subscription token (wdm_sub_): the free "
                             "consensus gives the rain now, and its licence forbids adding its answers up")
    own = client is None
    client = client or httpx.Client(base_url=os.environ["WELLBIAN_API_URL"].rstrip("/"), timeout=TIMEOUT)
    notes: list = []
    detail: Dict[str, Dict[str, Any]] = {zone: {} for zone in covered}
    consensus_of: Dict[str, Dict[str, Any]] = {}             # one call per city and per station,
    record_of: Dict[str, Tuple[str, Dict[str, Any]]] = {}    # however many zones they stand for
    rain_of: Dict[str, Tuple[str, Optional[float]]] = {}     # city -> the day read for its rain, and the mm
    said: set = set()

    def note(text: str) -> None:
        if text not in said:
            said.add(text)
            notes.append(text)

    measured: Dict[str, Dict[str, Any]] = {}  # zone -> consensus value and run, station value and record
    try:
        for zone in covered:
            city, station = places[zone]["city"], places[zone]["station"]
            if city not in consensus_of:
                consensus_of[city] = _get(client, path, {"city": city}, headers)
            consensus = consensus_of[city]
            here: Dict[str, Any] = {}
            value = _consensus_value(consensus, city, measure)
            if measure == "rain":
                if city not in rain_of:
                    rain_of[city] = _wetter_day(client, headers, city, consensus, value, note)
                value = rain_of[city][1]
            taken = _as_of(consensus)
            if value is None:
                note(f"wellbian has no verified consensus for {city}")
            elif taken is not None and now - taken > limit:
                note(f"wellbian's consensus for {city} is {(now - taken) / 60:.0f} minutes old, more than the "
                     f"{limit // 60} allowed: not read")
            elif taken is None and two_signals:
                note(f"wellbian's consensus for {city} carries no time: it cannot be shown to be current, not read")
            else:
                here["consensus"], here["run"] = value, _consensus_run(consensus, city)
                if measure == "rain":
                    here["run"] += f", rain of {rain_of[city][0]}"
            if station not in record_of:  # rain: the station's record of the day whose rain is read
                today = (rain_of[city][0] if measure == "rain"
                         else _get(client, f"/api/v1/station/{station}").get("stationToday"))
                record_of[station] = ((today, _get(client, f"/api/v1/station/{station}/{today}"))
                                      if isinstance(today, str) and today else ("", {}))
            today, record = record_of[station]
            value = _station_value(record, measure) if today else None
            if value is None:
                note(f"station {station} has no record for today")
            else:
                here["station"], here["record"] = value, f"{station} {today} {record.get('revision', '')}".strip()
            if measure == "rain" and "station" in here:
                seen = here.pop("station")
                here["reports"] = int(seen)
                if seen < rain_reports(rules):   # the station says it hardly rained: that is a reading, not a silence
                    here["station"] = 0.0
                    note(f"station {station} saw precipitation in {int(seen)} of its reports on {today}: it does "
                         f"not confirm the rain of {city}")
                elif "consensus" in here:        # it rained there: the station has no amount of its own to give
                    here["station"] = here["consensus"]
            measured[zone] = here
    finally:
        if own:
            client.close()

    readings: Readings = {"primary": {}, "confirm": {}}
    if not two_signals:
        basis: Dict[str, Dict[str, Any]] = {
            "primary": {"provider": PROVIDER, "product": "consensus", "measure": measure, "values": {}, "runs": {}},
            "confirm": {"provider": PROVIDER, "product": "station record", "measure": measure, "values": {}, "records": {}}}
        if measure == "rain":
            basis["primary"]["product"] = "consensus, rain added up over one day: the wetter of the day in progress and the day before"
            basis["confirm"]["product"] = "station record: the day's rain, if enough of its reports saw precipitation"
            basis["confirm"]["reports"] = {}
        gate = _rain_gate(measured, rules, official_client, note) if measure == "rain" else {}
        if gate:
            basis["primary"]["product"] += ", read only where the agency's heavy rain warning is in force"
            basis["primary"]["warnings"] = {}
        for zone, here in measured.items():
            unread = zone in gate and gate[zone][0] is None   # the agency could not be read: the first agent abstains
            if "consensus" in here and not unread:
                readings["primary"][zone] = fusion.measure_subscore(hazard, here["consensus"], rules)
                basis["primary"]["values"][zone], basis["primary"]["runs"][zone] = here["consensus"], here["run"]
                if zone in gate:
                    level, said = gate[zone]
                    basis["primary"]["warnings"][zone] = said
                    detail[zone]["warning"] = said
                    if level not in official.PAYING_LEVELS:   # rain without a warning: a reading of 0, not a silence
                        readings["primary"][zone] = 0.0
            if "station" in here:
                readings["confirm"][zone] = fusion.measure_subscore(hazard, here["station"], rules)
                basis["confirm"]["values"][zone], basis["confirm"]["records"][zone] = here["station"], here["record"]
                if measure == "rain":
                    basis["confirm"]["reports"][zone] = here["reports"]
            detail[zone].update({k: here[k] for k in ("consensus", "station", "reports") if k in here})
    else:
        basis = {
            "primary": {"provider": "official bulletin", "product": "typhoon analysis", "measure": measure,
                        "read_at": _stamp(now), "sources": {}, "values": {}, "bulletins": {}},
            "confirm": {"provider": PROVIDER, "product": "consensus now, held down to the station record",
                        "measure": measure, "read_at": _stamp(now), "values": {}, "consensus": {}, "station": {},
                        "runs": {}, "records": {}}}
        in_force: Dict[str, Optional[list]] = {}  # country -> bulletins, None when the agency could not be read
        for zone, here in measured.items():
            if "consensus" in here and "station" in here:
                wind = min(here["consensus"], here["station"])
                readings["confirm"][zone] = fusion.measure_subscore(hazard, wind, rules)
                for key, value in (("values", wind), ("consensus", here["consensus"]), ("station", here["station"]),
                                   ("runs", here["run"]), ("records", here["record"])):
                    basis["confirm"][key][zone] = value
                detail[zone].update(measured=wind, consensus=here["consensus"], station=here["station"])
            country = official.country_of(zone)
            if country not in in_force:
                try:
                    in_force[country], set_aside = official.read(country, rules, official_client, now, official_feed)
                    for text in set_aside:
                        note(text)
                    if set_aside and not in_force[country]:
                        in_force[country] = None  # the only bulletins are too old: where the typhoon is now is not known
                    else:
                        basis["primary"]["sources"][country] = official.config(rules)[country]["source"]
                except official.OfficialNotReady as exc:
                    in_force[country] = None
                    note(f"official source for {country}: {exc}")
            at = position(zone, rules)
            if in_force[country] is None:
                continue
            if at is None:
                note(f"{zone} has no position in the rules: it cannot be placed in a bulletin")
                continue
            wind, bulletin = official.strongest(in_force[country], *at, official.config(rules)[country]["asymmetric"])
            readings["primary"][zone] = fusion.measure_subscore(hazard, wind, rules)
            basis["primary"]["values"][zone] = wind
            basis["primary"]["bulletins"][zone] = bulletin.describe(*at) if bulletin else (
                "no active typhoon" if not in_force[country] else "outside the gale area of every active typhoon")
            detail[zone].update(official=wind, bulletin=basis["primary"]["bulletins"][zone])
    readings = {role: values for role, values in readings.items() if values}
    return {"readings": readings, "basis": {role: basis[role] for role in readings}, "notes": notes,
            "detail": detail, "at": int(now)}


def instrument_evidence(hazard: str, zones: Iterable[str], rules: Mapping[str, Any],
                        client: Optional[httpx.Client] = None, official_client: Optional[httpx.Client] = None,
                        now: Optional[float] = None,
                        official_feed: Optional[official.Feed] = None) -> Tuple[Readings, Dict[str, Dict[str, Any]]]:
    """(readings, basis) of `evidence`: what attest.attest() takes."""
    out = evidence(hazard, zones, rules, client, official_client, now, official_feed)
    return out["readings"], out["basis"]


def instrument_readings(hazard: str, zones: Iterable[str], rules: Mapping[str, Any],
                        client: Optional[httpx.Client] = None, official_client: Optional[httpx.Client] = None,
                        now: Optional[float] = None) -> Readings:
    """Readings of the two instrument roles for these zones."""
    return instrument_evidence(hazard, zones, rules, client, official_client, now)[0]

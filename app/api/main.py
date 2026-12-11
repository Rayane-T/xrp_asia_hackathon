"""Dashboard and API: three views (coordinator, survivor, donor) with a role switcher.

There is no real authentication in this proof of concept, as the plan states.
Bind it to localhost only. Routes that inject disasters or change a household's
status exist only when DEMO_MODE=1.
"""
from __future__ import annotations

import json
import os
import secrets
import logging
import re
import threading
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote, urlsplit
from typing import Any, Callable, Dict, List

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import db, registry, xrpl_client as xc
from app.api import verify_app
from app.config import get_settings
from app.disburse import engine, gifts, keeper, pool
from app.fraud import posthoc, precheck
from app.identity import verify
from app.needs import assess as needs
from app.offline import gateway, mesh, packet, receipt, sealed
from app.oracle import attest, council, cycle, field, intake, official, simulate, sources, watch
from app.rules import engine as rules_engine
from app.secrets_store import KeyStore

from app.api import live  # noqa: E402  the live view: the map of the reading and the ledger beside it

log = logging.getLogger("api")
TABS = {"live": "Live", "reviews": "Reviews", "funds": "Funds", "fraud": "Fraud", "sources": "Sources"}
WEB = Path(__file__).resolve().parent.parent / "web"
templates = Jinja2Templates(directory=str(WEB / "templates"))  # autoescape on for .html
app = FastAPI(title="Disaster relief on XRPL", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(WEB / "static")), name="static")

app.include_router(verify_app.router)

LAYERS = {"NATIONAL": "DonorNational", "PREFECTURE": "DonorPrefecture", "NGO": "DonorNGO",
          gifts.LAYER: "DonorCommunity"}  # the last one is funded by private people: see /give
MAX_GIFT = Decimal(1_000_000)
WALLET_RE = re.compile(r"^r[1-9A-HJ-NP-Za-km-z]{24,34}$")
DISASTER_RE = re.compile(r"^[A-Z]{2}-SIM-[0-9]{6,12}$")
ZONE_RE = re.compile(r"^[A-Z]{2}-[0-9]{2}-[0-9]{3}$")
ANY_DISASTER_RE = re.compile(r"^[A-Z]{2}-[A-Za-z0-9-]{3,40}$")  # simulated or from a live feed
FIELD_PATIENCE = 120  # seconds a ground report's own review waits for the fixed rhythm
_field_locks: Dict[str, threading.Lock] = {}
_jobs: Dict[str, str] = {}
_mesh: Dict[int, Dict[str, Any]] = {}


ALLOWED_HOSTS = {"127.0.0.1", "localhost", "testserver", "app"} | {
    h.strip() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()}


def _cross_site(request: Request) -> str:
    """Why this request must be refused, or ''. The dashboard has no login, so a page open in
    the operator's browser must not be able to drive it: unknown Host names are refused (DNS
    rebinding), and a state-changing request must come from the dashboard's own pages (CSRF)."""
    host = request.headers.get("host", "")
    if host.rsplit(":", 1)[0] not in ALLOWED_HOSTS:
        return "unknown host"
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin is not None and urlsplit(origin).netloc != host:
            return "cross-site request"
        if origin is None and request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            return "cross-site request"
    return ""


@app.middleware("http")
async def security_headers(request: Request, call_next):
    refusal = _cross_site(request)
    if refusal:
        return PlainTextResponse(refusal, status_code=403)
    response = await call_next(request)
    # The identity check page sets its own, wider policy (app/api/verify_app.py).
    response.headers.setdefault("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"  # "no-referrer" would turn our own forms' Origin into null
    response.headers["Cache-Control"] = "no-store"
    return response


@app.on_event("startup")
def start_keeper() -> None:
    threading.Thread(target=keeper.run_forever, daemon=True, name="keeper").start()
    threading.Thread(target=watch.run_forever, daemon=True, name="watch").start()  # reads only if WATCH_EVERY_SECONDS is set


def _demo_only() -> None:
    if not get_settings().demo_mode:
        raise HTTPException(status_code=404)


def _ctx(request: Request, **extra: Any) -> Dict[str, Any]:
    s = get_settings()
    return {"request": request, "explorer": s.explorer, "network": s.network, "demo": s.demo_mode,
            "layers": list(LAYERS), **extra}


def _positions() -> List[Dict[str, Any]]:
    ks = KeyStore()
    issuer, vault = ks.meta("issuer"), ks.meta("vault_id") or None
    out = []
    for layer, account in LAYERS.items():
        if not ks.has(account):
            continue  # a set-up from before this layer existed: scripts/bootstrap.py adds it
        p = pool.position(ks.address(account), issuer, vault)
        locked = db.one("SELECT COALESCE(sum(amount), 0) AS t FROM allocations WHERE layer = %s AND state = 'open'",
                        (layer,))["t"]
        out.append({"layer": layer, "address": ks.address(account),
                    "available": p.in_vault if vault else p.loose, "loose": p.loose, "locked": locked})
    return out


@app.get("/")
def home() -> RedirectResponse:
    return RedirectResponse("/coordinator", status_code=303)


# ---------------------------------------------------------------- coordinator
@app.get("/coordinator", response_class=HTMLResponse)
def coordinator(request: Request, tab: str = "live"):
    tab = tab if tab in TABS else "live"
    zones = db.query("SELECT zone_code, name FROM zones ORDER BY zone_code")
    hazards = rules_engine.load_rules(get_settings().rules_path)["hazards"]
    rules = rules_engine.load_rules(get_settings().rules_path)
    covered = sources.coverage(rules)
    return templates.TemplateResponse(request, "coordinator.html", _ctx(
        request, tab=tab, tabs=TABS, zones=zones, hazards=hazards, scenarios=simulate.SCENARIOS,
        live=sources.configured(), live_credit=sources.ATTRIBUTION,
        live_hazards={name: h for name, h in hazards.items() if sources.measure_of(name, rules)},
        live_zones=[dict(z, **covered[z["zone_code"]]) for z in zones if z["zone_code"] in covered],
        levels_json=json.dumps({name: [[str(lv["key"]), lv["label"]] for lv in h["levels"]]
                                for name, h in hazards.items()})))


@app.get("/frag/coordinator", response_class=HTMLResponse)
def coordinator_fragment(request: Request, tab: str = "all"):
    tab = tab if tab in TABS else "all"
    disasters = db.query(
        "SELECT d.*, (SELECT count(*) FROM allocations a WHERE a.disaster_id = d.id) AS escrows, "
        "(SELECT count(*) FROM allocations a WHERE a.disaster_id = d.id AND a.tranche > 1) AS topups, "
        "(SELECT COALESCE(max(seq), 0) / 100 FROM oracle_messages m WHERE m.disaster_id = d.id) AS reviews "
        "FROM disasters d ORDER BY created_at DESC LIMIT 5")
    for d in disasters:
        d["timeline"] = cycle.timeline(d["id"])
        d["waiting"] = bool(d["timeline"] and d["timeline"][-1]["waiting"])
        d["council"] = cycle.council_state(d["id"]) if d["waiting"] else None
        noted = db.one("SELECT body FROM notifications WHERE audience = 'coordinator' AND kind = 'overlap' "
                       "AND left(body, %s) = %s ORDER BY id DESC LIMIT 1", (len(d["id"]) + 1, d["id"] + ":"))
        d["overlap"] = noted["body"][len(d["id"]) + 2:] if noted else ""
        try:
            d["field"], d["field_waiting"] = intake.reports(d["id"])[:8], intake.waiting(d["id"])
        except Exception:  # a database from before ground reports existed: see scripts/upgrade_db.py
            d["field"], d["field_waiting"] = [], 0
    zones = db.query(
        "SELECT z.zone_code, z.name, s.score, s.tier, s.disaster_id, "
        "(SELECT count(*) FROM households h WHERE h.zone_code = z.zone_code) AS households "
        "FROM zones z LEFT JOIN LATERAL (SELECT zs.* FROM zone_scores zs JOIN disasters d ON d.id = zs.disaster_id "
        "WHERE zs.zone_code = z.zone_code ORDER BY d.created_at DESC LIMIT 1) s ON true ORDER BY z.zone_code")
    states = db.query("SELECT state, count(*) AS n, COALESCE(sum(amount), 0) AS total FROM allocations "
                      "GROUP BY state ORDER BY state")
    queue = db.query("SELECT id, zone_code, status, status_reason FROM households "
                     "WHERE status <> 'active' ORDER BY id")
    latest = db.one("SELECT disaster_id FROM oracle_messages ORDER BY created_at DESC, seq DESC LIMIT 1")
    protocol = db.query("SELECT seq, performative, sender, content FROM oracle_messages "
                        "WHERE disaster_id = %s AND seq >= (SELECT max(seq) / 100 * 100 FROM oracle_messages "
                        "WHERE disaster_id = %s) AND seq %% 100 < %s ORDER BY seq",
                        (latest["disaster_id"], latest["disaster_id"], cycle.COUNCIL_FROM)) if latest else []
    for m in protocol:
        m["stage"], m["step"] = ("first" if m["seq"] < 100 else f"review {m['seq'] // 100}"), m["seq"] % 100 + 1
    for m in protocol:
        c = m["content"]
        if m["performative"] == "INFORM":
            m["summary"] = ", ".join(f"{z} {v:g}" for z, v in c["subscores"].items()) + f" ({c['role']} source)"
        elif m["performative"] == "PROPOSE":
            decision = {"hold": "hold for the council", "refused": "review not opened", "no_change": "no change",
                        "top_up": "top up"}.get(c.get("outcome", ""), "")
            m["summary"] = ((f"{decision}: {c.get('reason', '')}. " if decision else "")
                            + ("scores in force: " if decision else "fused scores: ")
                            + ", ".join(f"{z} {v:g}" for z, v in c["scores"].items())
                            + (" (under the council's signed decision)" if c.get("approval") else ""))
        elif m["performative"] == "ACCEPT":
            m["summary"] = "verified the proposal and signed the attestation"
        else:
            m["summary"] = c.get("reason", "")
    rules = rules_engine.load_rules(get_settings().rules_path)
    return templates.TemplateResponse(request, "_coordinator.html", _ctx(
        request, disasters=disasters, zones=zones, states=states, queue=queue,
        positions=_positions(), jobs={k: v for k, v in _jobs.items() if not k.startswith("needs:")}, protocol=protocol, ground_reports=simulate.GROUND_REPORTS,
        review=rules["oracle"]["review"], watch_every=watch.interval(rules), watch_live=sources.configured(),
        watch_checks=[dict(c, when=time.strftime("%H:%M:%S", time.gmtime(c["at"] + 9 * 3600))) for c in reversed(watch.checks())][:5],
        watch_sources=", ".join(f"{c}: {v['source'].upper()}, analysis at most {v['max_age_minutes']} min old"
                                for c, v in sorted(official.config(rules).items())),
        watch_max_age=sources.max_age_seconds(rules) // 60,
        posthoc=db.query(
            "SELECT wallet, rule, detail, created_at FROM fraud_events WHERE stage = 'posthoc' "
            "AND rule IN ('fan_in_collector', 'freeze', 'clawback') ORDER BY id DESC LIMIT 8"),
        protocol_disaster=latest["disaster_id"] if latest else None, tab=tab))


def _live() -> Dict[str, Any]:
    rules = rules_engine.load_rules(get_settings().rules_path)

    def signers(disaster_id: str) -> int:
        rows = cycle.timeline(disaster_id)
        return rows[0]["signers"] if rows else 0

    return live.view(rules, watch.checks(), signers, live.STARTED)


@app.get("/frag/live", response_class=HTMLResponse)
def live_fragment(request: Request):
    """The steps of the latest reading, and what the ledger holds for the disaster it led to."""
    return templates.TemplateResponse(request, "_live.html", _ctx(
        request, jobs={k: v for k, v in _jobs.items() if not k.startswith("needs:")},
        playing=PLAY_NAMES.get(_playing["mode"], _playing["mode"]),
        refused=PLAY_NAMES.get(_playing["refused"], _playing["refused"]), **_live()))


@app.get("/live.json")
def live_scene() -> JSONResponse:
    """The same reading as plain figures, for the animated scene (app/web/static/app.js)."""
    return JSONResponse(dict(_live()["scene"], playing=PLAY_NAMES.get(_playing["mode"], _playing["mode"])))


def _created(summary: Dict[str, Any]) -> str:
    """One line for the coordinator on what an attestation paid, overlap with another disaster included."""
    line = f"{summary['created']} escrows created, {summary['failed']} failed"
    overlap = summary.get("overlap") or {}
    if overlap.get("households"):
        line += (f"; {overlap['households']} households already held aid from another running disaster: "
                 f"{overlap['difference']} receive the difference, {overlap['covered']} nothing more")
    return line


def _run_simulation(disaster_id: str, hazard: str, zone_level: Dict[str, str], scenario: str) -> None:
    try:
        settings = get_settings()
        rules = rules_engine.load_rules(settings.rules_path)
        readings = simulate.event(hazard, zone_level, rules, scenario=scenario, seed=disaster_id)
        out = attest.attest(disaster_id, hazard, readings,
                            rules["hazards"][hazard]["weights"],
                            rules_engine.rules_hash(settings.rules_path), simulated=True)
        if not out["attested"]:
            _jobs[disaster_id] = f"no attestation: {out['reason']}"
            return
        _jobs[disaster_id] = f"attested by {', '.join(out['signers'])}; creating escrows"
        summary = engine.run_from_attestation(out["hash"])
        _jobs[disaster_id] = _created(summary)
    except Exception as exc:  # shown to the coordinator; details stay in the server log
        log.exception("simulation failed")
        _jobs[disaster_id] = f"failed: {type(exc).__name__}"


@app.post("/sim/disaster")
async def sim_disaster(request: Request):
    """Simulation mode: fixture readings in, then the real path (signatures, multisig, escrows)."""
    _demo_only()
    form = await request.form()
    hazards = rules_engine.load_rules(get_settings().rules_path)["hazards"]
    hazard = str(form.get("hazard", "typhoon"))
    if hazard not in hazards:
        raise HTTPException(status_code=422, detail="unknown hazard")
    allowed = {str(lv["key"]) for lv in hazards[hazard]["levels"]}
    scenario = str(form.get("scenario", "normal"))
    if scenario not in simulate.SCENARIOS:
        raise HTTPException(status_code=422, detail="unknown scenario")
    zone_level = {}
    for key, value in form.items():
        if key.startswith("zone_") and value:
            zone = key[5:]
            if not ZONE_RE.match(zone) or value not in allowed:
                raise HTTPException(status_code=422, detail="invalid zone or level")
            zone_level[zone] = str(value)
    if not zone_level:
        raise HTTPException(status_code=422, detail="pick a level for at least one zone")
    if len(zone_level) > attest.MAX_ZONES:
        raise HTTPException(status_code=422, detail="too many zones")
    disaster_id = f"{hazards[hazard]['prefix']}-SIM-{int(time.time())}"  # not a ledger call: this handler is async
    _jobs[disaster_id] = "agents are scoring"
    threading.Thread(target=_run_simulation, args=(disaster_id, hazard, zone_level, scenario), daemon=True).start()
    return RedirectResponse("/coordinator", status_code=303)


def _run_live(disaster_id: str, hazard: str, zones: List[str]) -> None:
    try:
        settings = get_settings()
        rules = rules_engine.load_rules(settings.rules_path)
        try:
            readings, basis = sources.instrument_evidence(hazard, zones, rules)
        except sources.SourceNotReady as exc:
            _jobs[disaster_id] = f"no reading: {exc}"
            return
        measured = "; ".join(f"{role} {', '.join(f'{z} {v:g}' for z, v in sorted(b['values'].items()))}"
                             for role, b in sorted(basis.items()))
        out = attest.attest(disaster_id, hazard, readings, rules["hazards"][hazard]["weights"],
                            rules_engine.rules_hash(settings.rules_path), simulated=False, basis=basis)
        if not out["attested"]:
            _jobs[disaster_id] = f"sources read ({measured}); no attestation: {out['reason']}"
            return
        _jobs[disaster_id] = f"attested by {', '.join(out['signers'])}; creating escrows"
        summary = engine.run_from_attestation(out["hash"])
        _jobs[disaster_id] = _created(summary)
    except Exception as exc:  # shown to the coordinator; details stay in the server log
        log.exception("live reading failed")
        _jobs[disaster_id] = f"failed: {type(exc).__name__}"


@app.post("/live/disaster")
async def live_disaster(request: Request):
    """Read the instrument provider now for the zones picked, then the real path. Nothing is
    simulated: if the weather is calm no zone reaches the trigger and nothing is attested."""
    _demo_only()  # the dashboard has no login: its actions exist only in a demo
    form = await request.form()
    rules = rules_engine.load_rules(get_settings().rules_path)
    hazard = str(form.get("hazard", ""))
    if hazard not in rules["hazards"] or not sources.measure_of(hazard, rules):
        raise HTTPException(status_code=422, detail="the provider has no measure for this hazard")
    if not sources.configured():
        raise HTTPException(status_code=409, detail="the provider is not configured")
    covered = sources.coverage(rules)
    zones = sorted(key[5:] for key, value in form.items() if key.startswith("zone_") and value)
    if not zones or any(not ZONE_RE.match(z) or z not in covered for z in zones):
        raise HTTPException(status_code=422, detail="pick at least one zone the provider covers")
    disaster_id = f"{rules['hazards'][hazard]['prefix']}-LIVE-{int(time.time())}"
    _jobs[disaster_id] = "reading wellbian"
    threading.Thread(target=_run_live, args=(disaster_id, hazard, zones), daemon=True).start()
    return RedirectResponse("/coordinator", status_code=303)


_watch_busy = threading.Lock()


_playing: Dict[str, str] = {"mode": "", "refused": ""}   # what the watch is playing now, and a play asked meanwhile
PLAY_NAMES = {"simulated": "typhoon", "jebi": "typhoon", "live": ""}


def _watch_job(mode: str) -> None:
    """One reading of the typhoon watch asked from the dashboard ('live'), the invented typhoon
    ('simulated') or the replay of Typhoon Jebi ('jebi')."""
    if not _watch_busy.acquire(blocking=False):
        if mode == "live":
            return  # a reading is already running: a second one would only repeat it
        # Another play is asked: the one in progress stops at its next pause, and this one follows.
        _playing["refused"] = mode
        watch.halt()
        if not _watch_busy.acquire(timeout=300):
            _playing["refused"] = ""
            return
    watch.halt(False)
    _playing.update(mode=mode, refused="")
    try:
        rules = rules_engine.load_rules(get_settings().rules_path)
        if mode == "jebi":
            watch.replay_jebi(rules)
        elif mode == "simulated":
            watch.play(rules)
        elif mode in watch.PLAYS:
            watch.play_hazard(rules, mode)
        else:
            watch.tick(rules)
    except Exception:
        log.exception("typhoon watch failed")
    finally:
        _playing.update(mode="", refused="")
        _watch_busy.release()


@app.post("/watch/check")
def watch_check():
    """Read the two signals now, for real: the agency's bulletin and wellbian's wind. With no
    typhoon nothing is attested, and the reading says so."""
    _demo_only()  # the dashboard has no login: its actions exist only in a demo
    if not sources.configured():
        raise HTTPException(status_code=409, detail="the provider is not configured")
    threading.Thread(target=_watch_job, args=("live",), daemon=True).start()
    return RedirectResponse("/coordinator", status_code=303)


@app.post("/watch/simulate")
def watch_simulate():
    """Play an approaching typhoon through the watch: four readings, the real path at landfall."""
    _demo_only()
    threading.Thread(target=_watch_job, args=("simulated",), daemon=True).start()
    return RedirectResponse("/coordinator", status_code=303)


@app.post("/watch/play/{hazard}")
def watch_play(hazard: str):
    """Play an earthquake, a flood or a heatwave through the watch: one signal without the other
    first, which pays nothing, then both, and the real path."""
    _demo_only()
    rules = rules_engine.load_rules(get_settings().rules_path)
    if hazard not in watch.PLAYS or hazard not in rules["hazards"]:
        raise HTTPException(status_code=404, detail="no played demonstration for this hazard")
    threading.Thread(target=_watch_job, args=(hazard,), daemon=True).start()
    return RedirectResponse("/coordinator", status_code=303)


@app.post("/watch/replay")
def watch_replay():
    """Replay Typhoon Jebi (4 September 2018) through the watch: the agency's best track and the
    wind Kansai airport reported, reading by reading, the real path when both agree."""
    _demo_only()
    threading.Thread(target=_watch_job, args=("jebi",), daemon=True).start()
    return RedirectResponse("/coordinator", status_code=303)


def _review_job(disaster_id: str, work: Callable[[], Dict[str, Any]]) -> None:
    """A review of an attested disaster, in the background. Same real path as the first attestation."""
    try:
        out = work()
        decision = out.get("decision")
        if decision == "hold":
            advice = (out.get("council") or {}).get("recommended")
            _jobs[disaster_id] = (f"review held for the council: {out['reason']}. The parties' agents debated; "
                                  + (f"the facilitator recommends \"{council.LABEL[advice]}\"" if advice
                                     else "they reached no recommendation"))
        elif decision == "signed":
            _jobs[disaster_id] = (f"signature recorded: {out['signatures']} of {out['needed']} for "
                                  f"\"{council.LABEL[out['outcome']]}\"")
        elif decision == "set_aside":
            _jobs[disaster_id] = "held reports set aside by the council, decision on the ledger; nothing changed"
        elif decision == "refused" or not out["attested"]:
            why = out.get("reason", "")
            refusals = "; ".join(sorted(set(out.get("refusals", {}).values())))
            _jobs[disaster_id] = f"review not signed: {refusals or why}"
        elif decision == "no_change":
            _jobs[disaster_id] = "review signed: no change, no money moved"
        else:
            zones = ", ".join(f"{z} tier {a} to {b}" for z, (a, b) in sorted(out["raised"].items()))
            _jobs[disaster_id] = (f"review signed: top up ({zones}), {out['summary']['created']} escrows, "
                                  "nothing taken back")
    except Exception as exc:
        log.exception("review failed")
        _jobs[disaster_id] = f"failed: {type(exc).__name__}"


def _simulated_disaster(disaster_id: str) -> None:
    if not DISASTER_RE.match(disaster_id):
        raise HTTPException(status_code=422, detail="invalid disaster")
    known = db.one("SELECT attestation_hash, simulated FROM disasters WHERE id = %s", (disaster_id,))
    if known is None or not known["simulated"] or not re.fullmatch(r"[0-9A-F]{64}", known["attestation_hash"] or ""):
        raise HTTPException(status_code=404)


@app.post("/sim/disaster/{disaster_id}/reports")
def sim_ground_reports(disaster_id: str, reports: str = Form(..., max_length=16)):
    """Simulation mode: a new batch of ground reports arrives, and the committee reviews the disaster."""
    _demo_only()
    if not DISASTER_RE.match(disaster_id) or reports not in simulate.GROUND_REPORTS:
        raise HTTPException(status_code=422, detail="invalid disaster or report")
    _simulated_disaster(disaster_id)
    if cycle.pending_hold(disaster_id):
        raise HTTPException(status_code=409, detail="a review is waiting for the council")
    _jobs[disaster_id] = "new ground reports; the agents are reviewing"
    threading.Thread(target=_review_job, daemon=True, args=(
        disaster_id, lambda: cycle.run_review(disaster_id, cycle.demo_readings(disaster_id, reports)))).start()
    return RedirectResponse("/coordinator?tab=reviews", status_code=303)


# ---------------------------------------------------------------- field agent
def _attested_disaster(disaster_id: str) -> None:
    if not ANY_DISASTER_RE.match(disaster_id):
        raise HTTPException(status_code=422, detail="invalid disaster")
    known = db.one("SELECT attestation_hash FROM disasters WHERE id = %s", (disaster_id,))
    if known is None or not re.fullmatch(r"[0-9A-F]{64}", known["attestation_hash"] or ""):
        raise HTTPException(status_code=404)


def _field_review(disaster_id: str, note: str = "") -> None:
    """Open the review that a ground report calls for, when the rules allow one: not while the
    council holds a review, not before the fixed rhythm, and once for reports that arrive together."""
    if cycle.pending_hold(disaster_id):
        _jobs[disaster_id] = f"{note}a review is waiting for the council; the report counts at the next one"
        return
    wait, problem = intake.due(disaster_id)
    if problem:
        _jobs[disaster_id] = f"{note}no review: {problem}"
        return
    if wait > FIELD_PATIENCE:
        _jobs[disaster_id] = f"{note}kept for the next review, due in {wait} s (fixed rhythm)"
        return
    deadline = time.time() + wait + 60
    while wait > 0 and time.time() < deadline:
        _jobs[disaster_id] = f"{note}the next review opens in {wait} s (fixed rhythm)"
        time.sleep(min(wait, 2))
        wait = intake.due(disaster_id)[0]
    with _field_locks.setdefault(disaster_id, threading.Lock()):
        if not intake.waiting(disaster_id) or cycle.pending_hold(disaster_id):
            return  # a review that started meanwhile already looked at this report
        _jobs[disaster_id] = f"{note}the agents are reviewing"
        _review_job(disaster_id, lambda: intake.run_review(disaster_id))


def _field_job(disaster_id: str, report_id: int) -> None:
    try:
        result = intake.score(report_id)
        if not result.usable:
            _jobs[disaster_id] = f"ground report not usable ({result.scorer}): {result.reason}"
            return
        _field_review(disaster_id, f"ground report scored {result.score:g} by {result.scorer}; ")
    except Exception as exc:
        log.exception("ground report failed")
        _jobs[disaster_id] = f"ground report failed: {type(exc).__name__}"


def _field_agents() -> List[field.FieldAgent]:
    return field.config(rules_engine.load_rules(get_settings().rules_path))[0]


@app.get("/field", response_class=HTMLResponse)
def field_page(request: Request, agent: str = "", disaster: str = "", msg: str = ""):
    agents = _field_agents()
    me = next((a for a in agents if a.name == agent), agents[0])
    disasters = db.query("SELECT id, hazard, created_at FROM disasters WHERE attestation_hash ~ '^[0-9A-F]{64}$' "
                         "ORDER BY created_at DESC LIMIT 8")
    current = next((d for d in disasters if d["id"] == disaster), disasters[0] if disasters else None)
    zones = []
    if current:
        measured = intake.zones_of(current["id"])
        zones = [z for z in db.query("SELECT zone_code, name FROM zones ORDER BY zone_code")
                 if z["zone_code"] in measured]
    rules = rules_engine.load_rules(get_settings().rules_path)
    return templates.TemplateResponse(request, "field.html", _ctx(
        request, agents=agents, me=me, disasters=disasters, current=current, zones=zones, msg=msg[:200],
        problem=intake.ready(), max_chars=field.config(rules)[2], min_chars=field.MIN_CHARS))


@app.get("/frag/field", response_class=HTMLResponse)
def field_fragment(request: Request, agent: str = "", disaster: str = ""):
    if not ANY_DISASTER_RE.match(disaster) or agent not in {a.name for a in _field_agents()}:
        raise HTTPException(status_code=404)
    try:
        mine = [r for r in intake.reports(disaster) if r["reporter"] == agent]
    except Exception:
        mine = []
    return templates.TemplateResponse(request, "_field.html", _ctx(
        request, reports=mine, status=_jobs.get(disaster, ""), timeline=cycle.timeline(disaster)[-3:]))


@app.post("/field/report")
def field_report(disaster: str = Form(..., max_length=48), agent: str = Form(..., max_length=32),
                 zone: str = Form(..., max_length=16), text: str = Form(..., max_length=8000)):
    """A field agent files a ground report. In this demo the server signs it with the key it
    holds for the agent chosen on the page; checking, storing and scoring are the real path."""
    _demo_only()
    if not ZONE_RE.match(zone) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,31}", agent):
        raise HTTPException(status_code=422, detail="invalid zone or agent")
    _attested_disaster(disaster)
    back = f"/field?agent={agent}&disaster={disaster}"
    try:
        report_id = intake.receive(disaster, zone, agent, text)
    except ValueError as exc:
        return RedirectResponse(f"{back}&msg={quote('Not sent: ' + str(exc))}", status_code=303)
    _jobs[disaster] = "ground report received; the scorer is reading it"
    threading.Thread(target=_field_job, args=(disaster, report_id), daemon=True).start()
    return RedirectResponse(f"{back}&msg={quote('Report signed and sent.')}", status_code=303)


@app.post("/field/review/{disaster_id}")
def field_review(disaster_id: str):
    """The coordinator opens a review with the ground reports received so far."""
    _demo_only()
    _attested_disaster(disaster_id)
    if cycle.pending_hold(disaster_id):
        raise HTTPException(status_code=409, detail="a review is waiting for the council")
    _jobs[disaster_id] = "review with the ground reports requested"
    threading.Thread(target=_field_review, args=(disaster_id,), daemon=True).start()
    return RedirectResponse("/coordinator?tab=reviews", status_code=303)


@app.post("/council/{disaster_id}/open")
def council_open(disaster_id: str):
    """Open the council's debate on a held review, if it did not open when the review was held."""
    _demo_only()
    _attested_disaster(disaster_id)
    if not cycle.pending_hold(disaster_id):
        raise HTTPException(status_code=409, detail="no review is waiting for the council")
    _jobs[disaster_id] = "the council's agents are debating"
    threading.Thread(target=_review_job, daemon=True, args=(
        disaster_id, lambda: {"attested": False, "decision": "hold", "reason": "debate opened",
                              "council": cycle.open_council(disaster_id)})).start()
    return RedirectResponse("/coordinator?tab=reviews", status_code=303)


@app.post("/council/{disaster_id}/sign")
def council_sign(disaster_id: str, party: str = Form(..., max_length=32), outcome: str = Form(..., max_length=16)):
    """One council member signs one outcome for the held review. In this demo the dashboard signs
    for every party, because the backend holds the demo keys; the signatures and the quorum are real."""
    _demo_only()
    if outcome not in council.OUTCOMES or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,31}", party):
        raise HTTPException(status_code=422, detail="unknown party or outcome")
    _attested_disaster(disaster_id)
    state = cycle.council_state(disaster_id)
    if state is None:
        raise HTTPException(status_code=409, detail="no review is waiting for the council")
    member = next((p for p in state["parties"] if p["name"] == party), None)
    if member is None or outcome not in state["options"]:
        raise HTTPException(status_code=422, detail="unknown party or outcome")
    if member["signed"]:
        raise HTTPException(status_code=409, detail="this party already signed")
    _jobs[disaster_id] = f"{party} is signing"
    threading.Thread(target=_review_job, daemon=True,
                     args=(disaster_id, lambda: cycle.sign(disaster_id, party, outcome))).start()
    return RedirectResponse("/coordinator?tab=reviews", status_code=303)


@app.post("/coordinator/household/{household_id}/{decision}")
def review_household(household_id: int, decision: str):
    _demo_only()
    if decision not in ("approve", "reject"):
        raise HTTPException(status_code=404)
    status = "active" if decision == "approve" else "rejected"
    db.execute("UPDATE households SET status = %s, status_reason = %s WHERE id = %s AND status = 'hold'",
               (status, f"coordinator_{decision}", household_id))
    return RedirectResponse("/coordinator?tab=fraud", status_code=303)


@app.post("/coordinator/fraud/scan")
def fraud_scan():
    _demo_only()
    rules = rules_engine.load_rules(get_settings().rules_path)
    posthoc.scan(rules)  # flags for review only; nothing is denied until the coordinator confirms
    return RedirectResponse("/coordinator?tab=fraud", status_code=303)


@app.post("/coordinator/fraud/respond")
def fraud_respond(wallet: str = Form(..., max_length=40)):
    """Freeze and claw back. Only for a wallet the scan has flagged as a collector."""
    _demo_only()
    if not WALLET_RE.match(wallet):
        raise HTTPException(status_code=422, detail="invalid wallet")
    rules = rules_engine.load_rules(get_settings().rules_path)
    try:
        posthoc.confirm(wallet, rules)
    except LookupError:
        raise HTTPException(status_code=404)
    precheck.apply(rules)  # the confirmed wallets are now on the denylist
    return RedirectResponse("/coordinator?tab=fraud", status_code=303)


# ---------------------------------------------------------------- need score
def _need_view(h: Dict[str, Any], rules: Dict[str, Any]) -> Dict[str, Any]:
    """What the rules make of a household's record: the score, every line of it, and what it changes."""
    score, lines = rules_engine.need_breakdown(h["members"], h["prior_disasters"], h["conditions"], rules)
    return {"score": score, "lines": lines, "factor": rules_engine.need_factor(score, rules),
            "priority": [layer for layer, cfg in rules["donors"].items()
                         if "min_need" in cfg["who"] and score >= cfg["who"]["min_need"]]}


@app.get("/needs", response_class=HTMLResponse)
def needs_index(request: Request):
    rules = rules_engine.load_rules(get_settings().rules_path)
    rows = db.query(
        "SELECT h.id, h.zone_code, h.members, h.prior_disasters, h.situation, h.conditions, h.household_hash, "
        "a.voice, a.anchor_hash, a.consistent, a.findings FROM households h "
        "LEFT JOIN need_checks a ON a.id = h.need_check ORDER BY h.id")
    for r in rows:
        r["need"] = _need_view(r, rules)
        r["flags"] = [f for f in (r["findings"] or []) if f["status"] != "supported"]
    return templates.TemplateResponse(request, "needs_index.html", _ctx(
        request, rows=rows, cfg=rules["needs"],
        floors={layer: cfg["who"]["min_need"] for layer, cfg in rules["donors"].items() if "min_need" in cfg["who"]}))


@app.get("/needs/{household_id}", response_class=HTMLResponse)
def needs_page(request: Request, household_id: int):
    return templates.TemplateResponse(request, "needs.html", _ctx(request, h=_household(household_id)))


@app.get("/frag/needs/{household_id}", response_class=HTMLResponse)
def needs_fragment(request: Request, household_id: int):
    h = _household(household_id)
    rules = rules_engine.load_rules(get_settings().rules_path)
    return templates.TemplateResponse(request, "_needs.html", _ctx(
        request, h=h, need=_need_view(h, rules), a=needs.latest(household_id), listed=rules["needs"]["conditions"],
        stale=needs.stale(h, rules), job=_jobs.get(f"needs:{household_id}", "")))


def _needs_job(household_id: int) -> None:
    key = f"needs:{household_id}"
    try:
        out = needs.run([household_id])
        _jobs[key] = ("the record was checked again" + (", and the hash of the check is on the ledger"
                                                        if out["anchor"] else "; its hash is not anchored yet"))
    except Exception as exc:
        log.exception("need check failed")
        _jobs[key] = f"failed: {type(exc).__name__}"


@app.post("/needs/{household_id}/assess")
def needs_assess(household_id: int):
    """Have the agents check one household's record again. A check flags; it changes no score."""
    _demo_only()
    _household(household_id)
    key = f"needs:{household_id}"
    if _jobs.get(key) == "the agents are checking the record":
        raise HTTPException(status_code=409, detail="this household's record is already being checked")
    _jobs[key] = "the agents are checking the record"
    threading.Thread(target=_needs_job, args=(household_id,), daemon=True).start()
    return RedirectResponse(f"/needs/{household_id}", status_code=303)


# ------------------------------------------------------------------- survivor
def _household(household_id: int) -> dict:
    row = db.one("SELECT id, zone_code, members, prior_disasters, situation, conditions, need_check, "
                 "wallet_address, status, household_hash FROM households WHERE id = %s", (household_id,))
    if row is None:
        raise HTTPException(status_code=404)
    return row


@app.get("/survivor", response_class=HTMLResponse)
def survivor_index(request: Request):
    rows = db.query(
        "SELECT h.id, h.zone_code, h.members, h.prior_disasters, h.conditions, "
        "count(a.id) FILTER (WHERE a.state = 'open') AS open "
        "FROM households h LEFT JOIN allocations a ON a.household_id = h.id "
        "WHERE h.wallet_address IS NOT NULL GROUP BY h.id ORDER BY open DESC, h.id")
    rules = rules_engine.load_rules(get_settings().rules_path)
    for r in rows:
        r["need_score"] = rules_engine.need_breakdown(r["members"], r["prior_disasters"], r["conditions"], rules)[0]
    return templates.TemplateResponse(request, "survivor_index.html", _ctx(request, rows=rows))


@app.get("/survivor/{household_id}", response_class=HTMLResponse)
def survivor(request: Request, household_id: int, msg: str = ""):
    h = _household(household_id)
    demo_id = ""
    if get_settings().demo_mode:  # demo convenience: prefill the synthetic id
        demo_id = next((r["national_id"] for r in registry.synthetic_households()
                        if registry.salted_hash("household", r["key"]) == h["household_hash"]), "")
    return templates.TemplateResponse(request, "survivor.html", _ctx(
        request, h=h, demo_id=demo_id, msg=msg[:160]))


@app.get("/frag/survivor/{household_id}", response_class=HTMLResponse)
def survivor_fragment(request: Request, household_id: int):
    h = _household(household_id)
    now = xc.ledger_time()
    grants = db.query("SELECT disaster_id, tranche, layer, amount, state, cancel_after, create_hash, finish_hash, "
                      "cancel_hash FROM allocations WHERE household_id = %s ORDER BY id DESC LIMIT 12",
                      (household_id,))
    for g in grants:
        g["seconds_left"] = max(g["cancel_after"] - now, 0) if g["state"] == "open" else None
    ks = KeyStore()
    balance = pool.loose_balance(h["wallet_address"], ks.meta("issuer")) if h["wallet_address"] else 0
    verified = verify.credential_on_ledger(db.one("SELECT * FROM households WHERE id = %s", (household_id,)))
    feed = db.query("SELECT kind, body, tx_hash, created_at FROM notifications WHERE audience = %s "
                    "ORDER BY id DESC LIMIT 10", (f"household:{household_id}",))
    return templates.TemplateResponse(request, "_survivor.html", _ctx(
        request, h=h, grants=grants, balance=balance, mesh=_mesh.get(household_id), verified=verified, feed=feed,
        action_needed=not verified and any(g["state"] == "open" for g in grants)))


@app.post("/survivor/{household_id}/verify")
def survivor_verify(household_id: int, national_id: str = Form(..., max_length=64),
                    face_ok: str = Form(""), via_delegate: str = Form("")):
    _household(household_id)
    try:
        verify.verify_and_issue(household_id, national_id, face_ok == "on",
                                delegate="Delegate" if via_delegate == "on" else None)
        released = verify.claim(household_id)
        msg = f"Verified. {len(released)} grant(s) released."
    except PermissionError as exc:
        msg = f"Refused: {exc}"
    return RedirectResponse(f"/survivor/{household_id}?msg={msg}", status_code=303)


@app.post("/survivor/{household_id}/offline")
def survivor_offline(household_id: int):
    """Offline claim. The backend plays the phone here because it holds the demo keys, so the
    route exists only in demo mode. The gateway code it ends in is the real path."""
    _demo_only()
    h = _household(household_id)
    try:
        national_id = next((r["national_id"] for r in registry.synthetic_households()
                            if registry.salted_hash("household", r["key"]) == h["household_hash"]), "")
        ticket = gateway.enrol(household_id, national_id, face_ok=True)  # ID check, done while online
        raw = gateway.device_sign_claim(household_id, ticket)  # no network from here ...
        claim_sealed, receipt_key = sealed.seal(raw, gateway.public_key())
        radio = mesh.demo_mesh(loss=0.3)
        arrived = radio.send(mesh.SURVIVOR, claim_sealed, message_id=secrets.randbits(32))
        out_hops = len(radio.hops)
        trace = {"bytes": len(claim_sealed), "frames": len(mesh.fragment(claim_sealed, 0)),
                 "arrived": arrived is not None, "out": mesh.summary(radio),
                 "hops": [x for x in radio.hops if x.round == radio.hops[-1].round and x.delivered][-24:]}
        _mesh[household_id] = trace
        if arrived is None:
            msg = "The packet did not reach the gateway. The phone keeps retrying."
        else:
            answer = gateway.receive_sealed(arrived)  # ... until the gateway
            back = radio.send(mesh.GATEWAY, answer, message_id=secrets.randbits(32), destination=mesh.SURVIVOR)
            trace["back"] = mesh.summary(radio, since=out_hops)
            if back is None:
                msg = "Claim processed at the gateway. The receipt has not reached the phone yet."
            else:  # the phone opens and checks the receipt with what it kept from signing
                nonce = json.loads(raw.decode())["n"]
                seen = receipt.verify(sealed.open_receipt(back, receipt_key), KeyStore().address("IdentityBridge"), nonce)
                trace["receipt"] = seen
                msg = (f"Receipt received on the phone: {len(seen['released'])} grant(s) released."
                       if seen["ok"] else f"Receipt received on the phone: refused, {seen['why']}")
    except (PermissionError, packet.InvalidClaim, receipt.InvalidReceipt, sealed.SealError) as exc:
        msg = f"Refused: {exc}"
    return RedirectResponse(f"/survivor/{household_id}?msg={msg}", status_code=303)


@app.post("/survivor/{household_id}/revoke")
def survivor_revoke(household_id: int):
    """Lost or stolen phone: delete the credential on the ledger. Demo only, because a real
    deployment would take this report at a desk or a hotline, after its own checks."""
    _demo_only()
    _household(household_id)
    done = gateway.revoke(household_id)
    msg = ("Phone revoked: the credential is deleted on the ledger. A new ID check is needed to claim."
           if done else "Nothing to revoke: this wallet holds no credential.")
    return RedirectResponse(f"/survivor/{household_id}?msg={msg}", status_code=303)


# ---------------------------------------------------------------------- donor
@app.get("/donor/{layer}", response_class=HTMLResponse)
def donor(request: Request, layer: str):
    if layer not in LAYERS:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(request, "donor.html", _ctx(request, layer=layer))


@app.get("/frag/donor/{layer}", response_class=HTMLResponse)
def donor_fragment(request: Request, layer: str):
    if layer not in LAYERS:
        raise HTTPException(status_code=404)
    now = xc.ledger_time()
    position = next((p for p in _positions() if p["layer"] == layer), None)
    if position is None:
        raise HTTPException(status_code=409, detail="this layer has no account yet: run scripts/bootstrap.py")
    totals = {r["state"]: r["total"] for r in db.query(
        "SELECT state, sum(amount) AS total FROM allocations WHERE layer = %s GROUP BY state", (layer,))}
    rows = db.query(
        "SELECT a.id, a.disaster_id, h.zone_code, a.tier, a.amount, a.state, a.cancel_after, "
        "a.create_hash, a.finish_hash, a.cancel_hash, a.redeposit_hash FROM allocations a "
        "JOIN households h ON h.id = a.household_id WHERE a.layer = %s ORDER BY a.id DESC LIMIT 40", (layer,))
    for r in rows:
        r["seconds_left"] = max(r["cancel_after"] - now, 0) if r["state"] == "open" else None
    feed = db.query("SELECT kind, body, tx_hash, created_at FROM notifications WHERE audience = %s "
                    "ORDER BY id DESC LIMIT 10", (f"donor:{layer}",))
    return templates.TemplateResponse(request, "_donor.html", _ctx(
        request, layer=layer, position=position, totals=totals, rows=rows, feed=feed,
        job=_jobs.get(f"fund:{layer}"), community=layer == gifts.LAYER))


def _amount(text: str) -> Decimal:
    """A whole or decimal amount of RLUSD typed in a form, to the cent."""
    try:
        amount = Decimal(text.strip())
    except (InvalidOperation, ValueError):
        raise HTTPException(status_code=422, detail="the amount is not a number")
    if not amount.is_finite() or amount < 1 or amount > MAX_GIFT or amount != amount.quantize(Decimal("0.01")):
        raise HTTPException(status_code=422, detail="between 1 and 1,000,000 RLUSD, to the cent")
    return amount


def _fund_job(layer: str, amount: Decimal) -> None:
    key = f"fund:{layer}"
    try:
        gifts.add_funds(layer, LAYERS[layer], amount)
        _jobs[key] = f"{amount} RLUSD added to the pool"
    except Exception as exc:
        log.exception("adding funds failed")
        _jobs[key] = f"failed: {type(exc).__name__}"


@app.post("/donor/{layer}/fund")
def donor_fund(layer: str, amount: str = Form(..., max_length=16)):
    """A donor adds money to its layer, at any time. Demo: the issuer stands for the donor's bank."""
    _demo_only()
    if layer not in LAYERS or layer == gifts.LAYER:
        raise HTTPException(status_code=404)
    value = _amount(amount)
    _jobs[f"fund:{layer}"] = "sending to the pool"
    threading.Thread(target=_fund_job, args=(layer, value), daemon=True).start()
    return RedirectResponse(f"/donor/{layer}", status_code=303)


# ----------------------------------------------------------------------- give
def _paid_wards() -> List[Dict[str, Any]]:
    """Every ward a disaster paid, newest disaster first: what a gift can be given for."""
    return db.query(
        "SELECT d.id AS disaster_id, d.created_at, zs.zone_code, z.name, zs.tier FROM disasters d "
        "JOIN zone_scores zs ON zs.disaster_id = d.id JOIN zones z ON z.zone_code = zs.zone_code "
        "WHERE zs.tier >= 1 ORDER BY d.created_at DESC, zs.zone_code LIMIT 60")


@app.get("/give", response_class=HTMLResponse)
def give_page(request: Request):
    disasters: Dict[str, List[Dict[str, Any]]] = {}
    for row in _paid_wards():
        disasters.setdefault(row["disaster_id"], []).append(row)
    return templates.TemplateResponse(request, "give.html", _ctx(request, disasters=disasters))


@app.get("/frag/give", response_class=HTMLResponse)
def give_fragment(request: Request):
    position = next((p for p in _positions() if p["layer"] == gifts.LAYER), None)
    rows = db.query(
        "SELECT g.*, COALESCE(a.released, 0) AS released, COALESCE(a.locked, 0) AS locked, "
        "COALESCE(a.returned, 0) AS returned FROM gifts g LEFT JOIN LATERAL ("
        "SELECT sum(amount) FILTER (WHERE state = 'released') AS released, "
        "sum(amount) FILTER (WHERE state = 'open') AS locked, "
        "sum(amount) FILTER (WHERE state = 'expired') AS returned FROM allocations "
        "WHERE layer = %s AND disaster_id = g.disaster_id AND tranche = %s + g.id) a ON TRUE "
        "ORDER BY g.id DESC LIMIT 40", (gifts.LAYER, gifts.OPEN_TRANCHE))
    totals = db.one("SELECT COALESCE(sum(amount), 0) AS given, count(*) AS n FROM gifts")
    reached = {r["state"]: r["total"] for r in db.query(
        "SELECT state, sum(amount) AS total FROM allocations WHERE layer = %s GROUP BY state", (gifts.LAYER,))}
    return templates.TemplateResponse(request, "_give.html", _ctx(
        request, position=position, gifts=rows, totals=totals, reached=reached, job=_jobs.get("give"),
        rules=gifts.config(rules_engine.load_rules(get_settings().rules_path))))


def _give_job(amount: Decimal, name: str, disaster_id: str, zone: str) -> None:
    try:
        gifts.give(amount, name, disaster_id, zone)
        _jobs["give"] = "gift received on the ledger; putting it in the pool"
        shared = gifts.intake()
        mine = next((g for g in shared if g.get("escrows")), None)
        _jobs["give"] = (f"{mine['distributed']} RLUSD shared among {mine['escrows']} households" if mine
                         else "gift received and pooled")
    except Exception as exc:
        log.exception("gift failed")
        _jobs["give"] = f"failed: {type(exc).__name__}"


@app.post("/give")
def give(amount: str = Form(..., max_length=16), name: str = Form("", max_length=80),
         target: str = Form("", max_length=64)):
    """Demo: a private giver's wallet pays the community account, as anyone's wallet could."""
    _demo_only()
    value = _amount(amount)
    disaster_id, _, zone = target.partition("|")
    if disaster_id and not ANY_DISASTER_RE.match(disaster_id) or zone and not ZONE_RE.match(zone):
        raise HTTPException(status_code=422, detail="unknown disaster or ward")
    if disaster_id and not any(w["disaster_id"] == disaster_id and (not zone or w["zone_code"] == zone)
                               for w in _paid_wards()):
        raise HTTPException(status_code=422, detail="unknown disaster or ward")
    _jobs["give"] = "sending the gift"
    threading.Thread(target=_give_job, args=(value, name, disaster_id, zone), daemon=True).start()
    return RedirectResponse("/give", status_code=303)


@app.get("/healthz")
def healthz() -> Dict[str, Any]:
    return {"ok": True, "network": get_settings().network, "ledger_time": xc.ledger_time()}

"""Identity check for a survivor: the JSON routes behind the React page at /verify.

The page (verify-app/) runs the provider's check on the survivor's phone: Sumsub's WebSDK, or
Persona's embedded flow. These routes open the
check, read its verdict and, on green, let the identity bridge issue the credential and the
keeper release the aid. When no provider is configured the page falls back to the simulated
check, which is the same one as on the survivor's dashboard page.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field

from app import db, registry
from app.config import get_settings
from app.identity import kyc, verify

log = logging.getLogger("verify")
router = APIRouter()
BUILT = Path(__file__).resolve().parent.parent / "web" / "static" / "verify" / "index.html"

# The only page that loads anything from outside: the provider's check runs in a frame served
# by the provider and needs the camera. Every other page keeps the strict policy set in main.py.
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                               "frame-src https://*.sumsub.com https://*.withpersona.com; frame-ancestors 'none'",
    "Permissions-Policy": 'camera=(self "https://in.sumsub.com" "https://api.sumsub.com" '
                          '"https://inquiry.withpersona.com"), '
                          'microphone=(self "https://in.sumsub.com" "https://api.sumsub.com" '
                          '"https://inquiry.withpersona.com")',
}


class Simulated(BaseModel):
    national_id: str = Field(min_length=1, max_length=64)
    face_ok: bool = False


class SandboxVerdict(BaseModel):
    answer: str = Field(pattern="^(GREEN|RED)$")


def _household(household_id: int) -> dict:
    row = db.one("SELECT * FROM households WHERE id = %s AND wallet_address IS NOT NULL", (household_id,))
    if row is None:
        raise HTTPException(status_code=404)
    return row


def _state(household: dict, message: str = "") -> Dict[str, Any]:
    s = get_settings()
    session = kyc.current(household["id"])
    grants = db.query("SELECT disaster_id, layer, amount, state, finish_hash FROM allocations "
                      "WHERE household_id = %s ORDER BY id DESC LIMIT 12", (household["id"],))
    demo_id = ""
    if s.demo_mode and not kyc.configured():  # demo convenience, as on the survivor's page
        demo_id = next((r["national_id"] for r in registry.synthetic_households()
                        if registry.salted_hash("household", r["key"]) == household["household_hash"]), "")
    return {
        "household": {"id": household["id"], "zone": household["zone_code"], "wallet": household["wallet_address"]},
        "provider": kyc.provider() or "simulated",
        "verified": verify.credential_on_ledger(household),
        "check": {"state": session["state"], "detail": session["detail"] or ""} if session else None,
        "grants": [{**g, "amount": float(g["amount"])} for g in grants],
        "registryMatch": kyc.match_registry(),
        "demo": s.demo_mode, "demoId": demo_id, "explorer": s.explorer, "network": s.network,
        "message": message,
    }


def _release(household_id: int) -> str:
    try:
        released = verify.claim(household_id)
    except PermissionError as exc:
        return f"Refused: {exc}"
    return f"Verified. {len(released)} grant(s) released."


@router.get("/verify")
def verify_index() -> RedirectResponse:
    return RedirectResponse("/survivor", status_code=303)


@router.get("/verify/{household_id}")
def verify_page(household_id: int):
    _household(household_id)
    if not BUILT.exists():
        return PlainTextResponse("The verification page is not built. Run:  cd verify-app && npm ci && npm run build\n"
                                 "(docker compose builds it for you.)", status_code=503)
    return FileResponse(BUILT, media_type="text/html", headers=PAGE_HEADERS)


@router.get("/api/verify/{household_id}")
def verify_state(household_id: int):
    return _state(_household(household_id))


@router.post("/api/verify/{household_id}/session")
def verify_session(household_id: int):
    """Open (or continue) the check and hand the page a short-lived token for the WebSDK."""
    household = _household(household_id)
    if not kyc.configured():
        raise HTTPException(status_code=409, detail="No identity provider is configured")
    if household["status"] != "active":
        raise HTTPException(status_code=409, detail="This household is on hold. Contact the coordinator.")
    try:
        return kyc.begin(household_id)
    except kyc.ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.post("/api/verify/{household_id}/check")
def verify_check(household_id: int):
    """Read the verdict from Sumsub. On green: credential on the ledger, then the aid."""
    household = _household(household_id)
    session = kyc.current(household_id)
    message = ""
    if kyc.configured() and session is not None and session["state"] in kyc.OPEN_STATES:
        try:
            session = kyc.settle(session)
        except kyc.ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        if session["state"] == "approved":
            message = _release(household_id)
    return _state(household, message)


@router.post("/api/verify/{household_id}/sandbox-verdict")
def verify_sandbox_verdict(household_id: int, body: SandboxVerdict):
    """Demo only, and Sumsub accepts it only in its sandbox: set the review's answer by hand."""
    if not get_settings().demo_mode:
        raise HTTPException(status_code=404)
    _household(household_id)
    session = kyc.current(household_id)
    if kyc.provider() != "sumsub" or session is None or session["state"] not in kyc.OPEN_STATES:
        raise HTTPException(status_code=409, detail="Start the identity check first.")
    try:
        person = kyc.applicant(session["external_user_id"])
        if person is None:
            raise HTTPException(status_code=409, detail="Start the identity check first.")
        kyc.simulate_review(str(person["id"]), body.answer == "GREEN")
    except kyc.ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return verify_check(household_id)


@router.post("/api/verify/{household_id}/simulated")
def verify_simulated(household_id: int, body: Simulated):
    """Fallback without Sumsub: the simulated check of the survivor's page."""
    household = _household(household_id)
    if kyc.configured():
        raise HTTPException(status_code=409, detail="The identity provider is configured: use it.")
    try:
        verify.verify_and_issue(household_id, body.national_id, body.face_ok)
        message = _release(household_id)
    except PermissionError as exc:
        message = f"Refused: {exc}"
    return _state(household, message)


@router.post("/webhooks/sumsub")
async def sumsub_webhook(request: Request):
    """Sumsub says a review moved. The signature is checked, then the verdict is read from
    Sumsub's API: nothing in the webhook's body is believed except which check to look at."""
    if not (kyc.provider() == "sumsub" and kyc.webhook_secret()):
        raise HTTPException(status_code=404)
    raw = await request.body()
    if len(raw) > 65536 or not kyc.webhook_digest_ok(
            raw, request.headers.get("x-payload-digest", ""), request.headers.get("x-payload-digest-alg", "")):
        raise HTTPException(status_code=401)
    try:
        event = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400)
    session = kyc.by_external_id(str(event.get("externalUserId", ""))) if isinstance(event, dict) else None
    if session is not None and event.get("type") == "applicantReviewed":
        try:
            session = kyc.settle(session)
            if session["state"] == "approved":
                log.info("webhook: household %s %s", session["household_id"], _release(session["household_id"]))
        except kyc.ProviderError as exc:
            log.warning("webhook: %s", exc)
            return JSONResponse({"ok": False}, status_code=503)  # Sumsub sends it again later
    return {"ok": True}


@router.post("/webhooks/persona")
async def persona_webhook(request: Request):
    """Persona says an inquiry moved. Same rule as for Sumsub: the signature is checked, then
    the verdict is read from Persona's API."""
    if not (kyc.provider() == "persona" and kyc._env("PERSONA_WEBHOOK_SECRET")):
        raise HTTPException(status_code=404)
    raw = await request.body()
    if len(raw) > 1048576 or not kyc.persona_webhook_ok(raw, request.headers.get("persona-signature", "")):
        raise HTTPException(status_code=401)
    try:
        inquiry = json.loads(raw)["data"]["attributes"]["payload"]["data"]
        reference = (inquiry.get("attributes") or {}).get("reference-id") or \
            (inquiry.get("attributes") or {}).get("reference_id") or ""
    except (ValueError, KeyError, TypeError, AttributeError):
        return {"ok": True}  # signed, but not about an inquiry: nothing to do
    session = kyc.by_external_id(str(reference))
    if session is not None:
        try:
            session = kyc.settle(session)
            if session["state"] == "approved":
                log.info("webhook: household %s %s", session["household_id"], _release(session["household_id"]))
        except kyc.ProviderError as exc:
            log.warning("webhook: %s", exc)
            return JSONResponse({"ok": False}, status_code=503)  # Persona sends it again later
    return {"ok": True}

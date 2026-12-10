"""Identity provider: Sumsub does the document and face check, the bridge keeps the decision.

The survivor's phone talks to Sumsub through its WebSDK; photos and personal data stay
there. This service learns one thing per check, read from Sumsub's API over a signed
request: the review is green, red, or not finished. On green the identity bridge issues
RELIEF_VERIFIED to the household's wallet (app/identity/verify.py), exactly as the simulated
check does. Sumsub knows a household only as a random session id.

A webhook is a hint to read the verdict now, never the verdict itself: the answer always
comes from the API, so a forged webhook can release nothing.

Without SUMSUB_APP_TOKEN and SUMSUB_SECRET_KEY nothing here is used and the simulated check
of the survivor's page remains the only path.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

from app import db, registry
from app.identity import verify

API = "https://api.sumsub.com"
TOKEN_TTL = 600  # seconds an SDK access token stays valid
DIGESTS = {"HMAC_SHA256_HEX": hashlib.sha256, "HMAC_SHA512_HEX": hashlib.sha512}  # SHA1 is deprecated: refused
OPEN_STATES = ("started", "pending")


class ProviderError(RuntimeError):
    """Sumsub could not be reached or refused the request. Nothing was decided."""


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def configured() -> bool:
    return bool(_env("SUMSUB_APP_TOKEN") and _env("SUMSUB_SECRET_KEY"))


def level_name() -> str:
    return _env("SUMSUB_LEVEL_NAME") or "basic-kyc-level"


def match_registry() -> bool:
    """Production behaviour: the document number read by Sumsub must be the registry's.
    Off by default because the sandbox returns mock document data."""
    return _env("SUMSUB_MATCH_REGISTRY") == "1"


# ------------------------------------------------------------------ Sumsub API
def signature(secret: str, ts: int, method: str, path: str, body: bytes = b"") -> str:
    """X-App-Access-Sig: HMAC-SHA256 of timestamp + METHOD + path with query + body, lowercase hex."""
    message = str(ts).encode() + method.upper().encode() + path.encode() + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def _call(method: str, path: str, payload: Optional[dict] = None) -> Optional[Dict[str, Any]]:
    """One signed request. Returns the JSON answer, or None on 404."""
    if not configured():
        raise ProviderError("Sumsub is not configured")
    body = json.dumps(payload, separators=(",", ":")).encode() if payload is not None else b""
    ts = int(time.time())
    headers = {
        "X-App-Token": _env("SUMSUB_APP_TOKEN"),
        "X-App-Access-Ts": str(ts),
        "X-App-Access-Sig": signature(_env("SUMSUB_SECRET_KEY"), ts, method, path, body),
        "Accept": "application/json",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    try:
        response = httpx.request(method, (_env("SUMSUB_API_URL") or API) + path, content=body or None,
                                 headers=headers, timeout=10)
    except httpx.HTTPError as exc:
        raise ProviderError(f"Sumsub is not reachable: {type(exc).__name__}") from exc
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        # The answer may describe the applicant: keep only the status and Sumsub's own description.
        try:
            why = str(response.json().get("description", ""))[:160]
        except ValueError:
            why = ""
        raise ProviderError(f"Sumsub answered {response.status_code}" + (f": {why}" if why else ""))
    return response.json()


def access_token(external_user_id: str) -> str:
    answer = _call("POST", "/resources/accessTokens/sdk",
                   {"userId": external_user_id, "levelName": level_name(), "ttlInSecs": TOKEN_TTL})
    if not answer or not answer.get("token"):
        raise ProviderError("Sumsub returned no access token (does the level in SUMSUB_LEVEL_NAME exist?)")
    return answer["token"]


def applicant(external_user_id: str) -> Optional[Dict[str, Any]]:
    """The applicant Sumsub created for this session, or None before the SDK was opened."""
    return _call("GET", f"/resources/applicants/-;externalUserId={quote(external_user_id, safe='')}/one")


def review(applicant_id: str) -> Dict[str, Any]:
    return _call("GET", f"/resources/applicants/{quote(applicant_id, safe='')}/status") or {}


def verdict(status: Dict[str, Any]) -> str:
    """'green', 'red' or 'pending'. An answer counts only once the review is completed."""
    if status.get("reviewStatus") != "completed":
        return "pending"
    answer = (status.get("reviewResult") or {}).get("reviewAnswer")
    return {"GREEN": "green", "RED": "red"}.get(answer, "pending")


def simulate_review(applicant_id: str, green: bool) -> None:
    """Sandbox only (Sumsub answers 400 elsewhere): set the review's answer by hand."""
    payload: Dict[str, Any] = {"reviewAnswer": "GREEN", "rejectLabels": []}
    if not green:
        payload = {"reviewAnswer": "RED", "rejectLabels": ["FORGERY"], "reviewRejectType": "FINAL",
                   "clientComment": "Rejected by hand in the sandbox.",
                   "moderationComment": "The document could not be accepted."}
    _call("POST", f"/resources/applicants/{quote(applicant_id, safe='')}/status/testCompleted", payload)


def document_numbers(person: Dict[str, Any]) -> List[str]:
    docs = ((person.get("info") or {}).get("idDocs") or []) + ((person.get("fixedInfo") or {}).get("idDocs") or [])
    return [str(d["number"]).strip() for d in docs if d.get("number")]


# ------------------------------------------------------------------ webhook
def webhook_secret() -> str:
    return _env("SUMSUB_WEBHOOK_SECRET")


def webhook_digest_ok(raw: bytes, digest: str, algorithm: str) -> bool:
    """x-payload-digest must be the HMAC of the raw body under the webhook's own secret."""
    make = DIGESTS.get(algorithm or "HMAC_SHA256_HEX")
    secret = webhook_secret()
    if make is None or not secret or not digest:
        return False
    return hmac.compare_digest(hmac.new(secret.encode(), raw, make).hexdigest(), digest.strip().lower())


# ------------------------------------------------------------------ sessions
def current(household_id: int) -> Optional[dict]:
    return db.one("SELECT * FROM kyc_sessions WHERE household_id = %s ORDER BY id DESC LIMIT 1", (household_id,))


def open_session(household_id: int) -> dict:
    """The household's unfinished check, or a new one. A finished check is never reopened:
    after a refusal or a revoked phone, the person goes through a new one."""
    with db.advisory_lock(f"kyc-household-{household_id}"):
        row = current(household_id)
        if row is not None and row["state"] in OPEN_STATES:
            return row
        return db.one("INSERT INTO kyc_sessions (household_id, external_user_id) VALUES (%s, %s) RETURNING *",
                      (household_id, f"relief-{secrets.token_hex(16)}"))


def by_external_id(external_user_id: str) -> Optional[dict]:
    return db.one("SELECT * FROM kyc_sessions WHERE external_user_id = %s", (external_user_id,))


def _close(session: dict, state: str, detail: str, applicant_id: Optional[str]) -> dict:
    return db.one("UPDATE kyc_sessions SET state = %s, detail = %s, applicant_id = COALESCE(%s, applicant_id), "
                  "updated_at = now() WHERE id = %s RETURNING *", (state, detail[:200], applicant_id, session["id"]))


def _refuse(session: dict, why: str, applicant_id: str) -> dict:
    db.execute("INSERT INTO fraud_events (household_id, stage, rule, score, outcome, detail) "
               "VALUES (%s, 'precheck', 'id_check_failed', 0, 'flag', %s)", (session["household_id"], why[:200]))
    return _close(session, "rejected", why, applicant_id)


def settle(session: dict) -> dict:
    """Read the verdict from Sumsub and act on it once. Safe to call from the page's polling
    and from the webhook at the same time."""
    with db.advisory_lock(f"kyc-session-{session['id']}"):
        session = db.one("SELECT * FROM kyc_sessions WHERE id = %s", (session["id"],))
        if session["state"] not in OPEN_STATES:
            return session
        person = applicant(session["external_user_id"])
        if person is None:
            return session
        applicant_id = str(person.get("id", ""))
        answer = verdict(review(applicant_id)) if applicant_id else "pending"
        if answer == "pending":
            return _close(session, "pending", "", applicant_id)
        if answer == "red":
            return _refuse(session, "the identity provider rejected the check", applicant_id)
        household = db.one("SELECT * FROM households WHERE id = %s", (session["household_id"],))
        if household["status"] != "active":
            return _refuse(session, "the household is not active in the registry", applicant_id)
        if match_registry():
            wanted = household["national_id_hash"]
            hashes = [registry.salted_hash("nid", number) for number in document_numbers(person)]
            if not any(hmac.compare_digest(h, wanted) for h in hashes):
                return _refuse(session, "the verified document is not the one in the registry", applicant_id)
        verify.issue_and_accept(session["household_id"])
        return _close(session, "approved", "registry match checked" if match_registry()
                      else "registry match not checked (sandbox data)", applicant_id)

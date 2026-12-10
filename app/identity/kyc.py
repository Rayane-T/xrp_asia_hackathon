"""Identity provider: Sumsub or Persona does the document and face check, the bridge keeps the decision.

The survivor's phone talks to the provider (Sumsub's WebSDK, or Persona's embedded flow);
photos and personal data stay there. This service learns one thing per check, read
from the provider's API: green, red, or not finished. On green the identity bridge issues
RELIEF_VERIFIED to the household's wallet (app/identity/verify.py), exactly as the simulated
check does. The provider knows a household only as a random session id.

A webhook is a hint to read the verdict now, never the verdict itself: the answer always
comes from the API, so a forged webhook can release nothing.

The provider is the one whose keys are set (SUMSUB_APP_TOKEN and SUMSUB_SECRET_KEY, or
PERSONA_API_KEY and PERSONA_TEMPLATE_ID); KYC_PROVIDER chooses when both are. Without keys nothing
here is used and the simulated check of the survivor's page remains the only path.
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
PERSONA_API = "https://api.withpersona.com/api/v1"
PERSONA_VERSION = "2025-10-27"
PERSONA_RED = ("declined", "failed")
PERSONA_OVER = ("expired",)  # nothing was decided and nothing more will be
WEBHOOK_MAX_SKEW = 300  # seconds a Persona webhook's timestamp may differ from this clock
TOKEN_TTL = 600  # seconds an SDK access token stays valid
DIGESTS = {"HMAC_SHA256_HEX": hashlib.sha256, "HMAC_SHA512_HEX": hashlib.sha512}  # SHA1 is deprecated: refused
OPEN_STATES = ("started", "pending")


class ProviderError(RuntimeError):
    """The provider could not be reached or refused the request. Nothing was decided."""


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def provider() -> str:
    """'sumsub', 'persona', or '' when no provider has its keys."""
    ready = [name for name, keys in (("sumsub", ("SUMSUB_APP_TOKEN", "SUMSUB_SECRET_KEY")),
                                     ("persona", ("PERSONA_API_KEY", "PERSONA_TEMPLATE_ID")))
             if all(_env(k) for k in keys)]
    wanted = _env("KYC_PROVIDER").lower()
    if wanted:
        return wanted if wanted in ready else ""
    return ready[0] if ready else ""


def configured() -> bool:
    return provider() != ""


def level_name() -> str:
    return _env("SUMSUB_LEVEL_NAME") or "basic-kyc-level"


def match_registry() -> bool:
    """Production behaviour: the document number read by the provider must be the registry's.
    Off by default because a sandbox returns mock document data."""
    return "1" in (_env("KYC_MATCH_REGISTRY"), _env("SUMSUB_MATCH_REGISTRY"))


# ------------------------------------------------------------------ Sumsub API
def signature(secret: str, ts: int, method: str, path: str, body: bytes = b"") -> str:
    """X-App-Access-Sig: HMAC-SHA256 of timestamp + METHOD + path with query + body, lowercase hex."""
    message = str(ts).encode() + method.upper().encode() + path.encode() + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def _call(method: str, path: str, payload: Optional[dict] = None) -> Optional[Dict[str, Any]]:
    """One signed request. Returns the JSON answer, or None on 404."""
    if provider() != "sumsub":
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


# ------------------------------------------------------------------ Persona API
def _persona(method: str, path: str, payload: Optional[dict] = None) -> Optional[Dict[str, Any]]:
    """One request with the API key. Returns the JSON answer, or None on 404."""
    if provider() != "persona":
        raise ProviderError("Persona is not configured")
    headers = {"Authorization": f"Bearer {_env('PERSONA_API_KEY')}", "Persona-Version": PERSONA_VERSION,
               "Key-Inflection": "kebab", "Accept": "application/json"}
    try:
        response = httpx.request(method, (_env("PERSONA_API_URL") or PERSONA_API) + path, json=payload,
                                 headers=headers, timeout=10)
    except httpx.HTTPError as exc:
        raise ProviderError(f"Persona is not reachable: {type(exc).__name__}") from exc
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        try:  # Persona's errors describe the request ("title", "details"), never the person
            first = (response.json().get("errors") or [{}])[0]
            why = " - ".join(str(first[k]) for k in ("title", "details") if first.get(k))[:300]
        except (ValueError, AttributeError, IndexError, TypeError):
            why = ""
        raise ProviderError(f"Persona answered {response.status_code}" + (f": {why}" if why else ""))
    return response.json()


def persona_green() -> tuple:
    """Statuses that count as verified. "approved" is set by the template's workflow (the KYC
    solution approves a passed inquiry by itself). A template with no such workflow stops at
    "completed": add it with PERSONA_GREEN_STATUSES=approved,completed."""
    wanted = tuple(x.strip() for x in _env("PERSONA_GREEN_STATUSES").lower().split(",") if x.strip())
    return tuple(x for x in wanted if x in ("approved", "completed")) or ("approved",)


def persona_create(external_user_id: str) -> str:
    """A new inquiry, created here so the browser cannot choose who it is for. Returns its id."""
    answer = _persona("POST", "/inquiries", {"data": {"attributes": {
        "inquiry-template-id": _env("PERSONA_TEMPLATE_ID"), "reference-id": external_user_id}}})
    inquiry_id = str(((answer or {}).get("data") or {}).get("id", ""))
    if not inquiry_id.startswith("inq_"):
        raise ProviderError("Persona returned no inquiry (does the template in PERSONA_TEMPLATE_ID exist?)")
    return inquiry_id


def persona_inquiry(inquiry_id: str) -> Optional[Dict[str, Any]]:
    """The inquiry's attributes (status, reference-id, fields), or None if Persona has none."""
    answer = _persona("GET", f"/inquiries/{quote(inquiry_id, safe='')}")
    data = (answer or {}).get("data")
    return (data.get("attributes") or {}) if isinstance(data, dict) else None


def persona_resume(inquiry_id: str) -> str:
    """A started inquiry can only be continued with a session token."""
    answer = _persona("POST", f"/inquiries/{quote(inquiry_id, safe='')}/resume", {"meta": {}})
    return str(((answer or {}).get("meta") or {}).get("session-token", ""))


def persona_verdict(inquiry: Dict[str, Any]) -> str:
    """'green', 'red', 'over' (expired: start again) or 'pending'. "needs_review" is pending:
    a person still has to decide."""
    status = str(inquiry.get("status", "")).lower()
    return "green" if status in persona_green() else "red" if status in PERSONA_RED else \
        "over" if status in PERSONA_OVER else "pending"


def persona_document_numbers(inquiry: Dict[str, Any]) -> List[str]:
    field = (inquiry.get("fields") or {}).get("identification-number")
    value = field.get("value") if isinstance(field, dict) else field
    return [str(value).strip()] if value else []


def persona_webhook_ok(raw: bytes, header: str, now: Optional[float] = None) -> bool:
    """Persona-Signature holds one or more "t=<unix time>,v1=<hex>" sets (two while a secret is
    rotated). v1 is the HMAC-SHA256 of "<t>.<raw body>" under the webhook's secret."""
    secret = _env("PERSONA_WEBHOOK_SECRET")
    if not secret:
        return False
    for part in header.split():
        pairs = dict(item.split("=", 1) for item in part.split(",") if "=" in item)
        t, v1 = pairs.get("t", ""), pairs.get("v1", "")
        if not t.isdigit() or not v1 or abs((now or time.time()) - int(t)) > WEBHOOK_MAX_SKEW:
            continue
        expected = hmac.new(secret.encode(), t.encode() + b"." + raw, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, v1.strip().lower()):
            return True
    return False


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


def begin(household_id: int) -> Dict[str, str]:
    """Open or continue the household's check and return what the page needs to show it:
    {"token"} for Sumsub's WebSDK, {"inquiryId", "sessionToken"?, "environmentId"?} for Persona."""
    session = open_session(household_id)
    if provider() == "sumsub":
        return {"token": access_token(session["external_user_id"])}
    inquiry_id = session["applicant_id"]
    if not inquiry_id:
        inquiry_id = persona_create(session["external_user_id"])
        _close(session, "started", "", inquiry_id)
    out = {"inquiryId": inquiry_id}
    if _env("PERSONA_ENVIRONMENT_ID"):
        out["environmentId"] = _env("PERSONA_ENVIRONMENT_ID")
    inquiry = persona_inquiry(inquiry_id) or {}
    if str(inquiry.get("status", "")).lower() == "pending":  # already started on some device
        out["sessionToken"] = persona_resume(inquiry_id)
    return out


def _read(session: dict) -> Optional[Dict[str, Any]]:
    """What the provider says about this check: answer, its own id, the document numbers.
    None before the provider knows the check."""
    if provider() == "sumsub":
        person = applicant(session["external_user_id"])
        if person is None:
            return None
        applicant_id = str(person.get("id", ""))
        return {"answer": verdict(review(applicant_id)) if applicant_id else "pending", "id": applicant_id,
                "numbers": document_numbers(person)}
    if not session["applicant_id"]:
        return None
    inquiry = persona_inquiry(session["applicant_id"])
    if inquiry is None:
        return None
    if inquiry.get("reference-id") != session["external_user_id"]:
        raise ProviderError("Persona's inquiry does not belong to this check")
    return {"answer": persona_verdict(inquiry), "id": session["applicant_id"],
            "numbers": persona_document_numbers(inquiry)}


def settle(session: dict) -> dict:
    """Read the verdict from the provider and act on it once. Safe to call from the page's
    polling and from the webhook at the same time."""
    with db.advisory_lock(f"kyc-session-{session['id']}"):
        session = db.one("SELECT * FROM kyc_sessions WHERE id = %s", (session["id"],))
        if session["state"] not in OPEN_STATES:
            return session
        seen = _read(session)
        if seen is None:
            return session
        answer, applicant_id = seen["answer"], seen["id"]
        if answer == "pending":
            return _close(session, "pending", "", applicant_id)
        if answer == "over":  # not a refusal of the person: no fraud event
            return _close(session, "rejected", "the check expired before it was finished", applicant_id)
        if answer == "red":
            return _refuse(session, "the identity provider rejected the check", applicant_id)
        household = db.one("SELECT * FROM households WHERE id = %s", (session["household_id"],))
        if household["status"] != "active":
            return _refuse(session, "the household is not active in the registry", applicant_id)
        if match_registry():
            wanted = household["national_id_hash"]
            hashes = [registry.salted_hash("nid", number) for number in seen["numbers"]]
            if not any(hmac.compare_digest(h, wanted) for h in hashes):
                return _refuse(session, "the verified document is not the one in the registry", applicant_id)
        verify.issue_and_accept(session["household_id"])
        return _close(session, "approved", "registry match checked" if match_registry()
                      else "registry match not checked (sandbox data)", applicant_id)

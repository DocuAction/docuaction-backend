"""
Microsoft Entra ID (Azure AD) SSO — an ADDITIONAL sign-in option that lives
alongside the existing email/password authentication. It does not touch, wrap, or
replace the password flow in app/api/routes.py; it only adds two GET endpoints and
mints the SAME application JWT (via create_token_pair) so downstream authz is
identical regardless of how the user signed in.

Flow (OAuth 2.0 authorization-code, confidential client with a client secret):
  GET /api/auth/login/azure     -> 307 redirect to the Microsoft authorize endpoint
  GET /api/auth/callback/azure  -> exchanges the code, resolves/creates the local
                                   user, mints the app token pair, and redirects the
                                   browser to the frontend landing URL with the token
                                   in the URL fragment (no frontend code was modified).

Configuration (environment variables; if any are missing the endpoints return 503
and the rest of the app is unaffected):
  AZURE_AD_CLIENT_ID, AZURE_AD_CLIENT_SECRET, AZURE_AD_TENANT_ID   (required)
  AZURE_AD_DEFAULT_ROLE           default 'viewer' (least privilege on first login)
  AZURE_AD_POST_LOGIN_REDIRECT    default 'https://app.docuaction.io/auth/callback'
  AZURE_AD_ID_TOKEN_VALIDATION    Read for compatibility only; it grants nothing.
                                  The ID token is ALWAYS validated (RS256 signature
                                  against the tenant JWKS, iss, aud, exp/nbf, tid,
                                  nonce) and a sign-in proceeds only on the validated
                                  claims: 403 on any validation failure, 502 if the
                                  JWKS cannot be fetched. The former 'audit' mode, which
                                  logged a failure and then signed the user in on
                                  UNVERIFIED claims, no longer exists. Unset, blank or
                                  'enforce' are silent; 'audit' or any other value logs
                                  one fixed startup warning saying it is ignored
                                  (nothing derived from the value is logged).

LOCKOUT RISK (explicit, not yet retired): enforcement means every SSO sign-in
depends on the tenant's published signing keys passing jwt_codec's key rules (RSA,
>= 2048 bits, `use` absent or sig, `alg` absent or RS256, no private members). The
live tenant JWKS has never been checked against those rules. Before this code
reaches an environment, an operator must save the tenant JWKS and run
scripts/entra_jwks_key_check.py on it; a FAIL there means SSO users would be
locked out. That check covers the keys ONLY. Enforcement also depends on real
tokens carrying an acceptable iss, aud, exp/nbf, tid, nonce and sub, and on the
JWKS endpoint being reachable at sign-in when no key is cached; none of that has
been observed against the live tenant. The first proof is a real SSO sign-in on
DEV, with the revision to roll back to named beforehand. There is no configuration
switch back: rollback is reactivating the previous revision. Accounts created by
SSO have no usable password, so only accounts with a real password can still
sign in during such an outage.
"""
import os
import asyncio
import hmac
import time
import logging
import secrets as _secrets
from datetime import datetime, timedelta
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Request, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from app.core.jwt_codec import (
    JWTError, decode_rs256_jwk, unverified_alg_and_kid,
)
from app.core.token_purpose import OAUTH_STATE, TokenPurposeError, decode_for_purpose, mint
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import create_token_pair, hash_password, ROLE_HIERARCHY, wait_out_revocation_second
from app.models.database import User

logger = logging.getLogger("docuaction.azure_auth")
router = APIRouter()

CLIENT_ID = os.getenv("AZURE_AD_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("AZURE_AD_CLIENT_SECRET", "").strip()
TENANT_ID = os.getenv("AZURE_AD_TENANT_ID", "").strip()
DEFAULT_ROLE = (os.getenv("AZURE_AD_DEFAULT_ROLE", "viewer").strip() or "viewer")
POST_LOGIN_REDIRECT = os.getenv(
    "AZURE_AD_POST_LOGIN_REDIRECT", "https://app.docuaction.io/auth/callback"
).strip()

AUTHORITY = f"https://login.microsoftonline.com/{TENANT_ID}"
# ID-token validation is ALWAYS enforced. AZURE_AD_ID_TOKEN_VALIDATION used to select
# between 'audit' (log a validation failure, then sign in on the unverified claims)
# and 'enforce'. The audit path is gone: there is no code that reads the claims of a
# token that failed validation. The variable is still read so that a deployment which
# sets it is told, once, at startup, that the value has no effect; nothing it can
# contain changes what the callback accepts. The warning is a fixed sentence: nothing
# derived from the value (not even its length) is logged.
ID_TOKEN_VALIDATION_MODE = "enforce"         # the only mode; logged as mode=enforce


def resolve_id_token_validation_mode(raw) -> str:
    """Always 'enforce'. Reports, once, a configured value that no longer does anything.

    Unset, blank or 'enforce' (any case, surrounding whitespace ignored) -> silent.
    'audit' -> a warning that audit mode no longer admits a sign-in. Any other value
    -> a warning that the value is not recognised. Both are fixed sentences with no
    arguments, so a secret pasted into this setting by mistake cannot reach the log.
    """
    value = (raw or "").strip().lower()
    if not value or value == ID_TOKEN_VALIDATION_MODE:
        return ID_TOKEN_VALIDATION_MODE
    log = logging.getLogger("docuaction.azure_auth")
    if value == "audit":
        log.warning(
            "AZURE_AD_ID_TOKEN_VALIDATION=audit is IGNORED: audit mode no longer exists. "
            "ID-token validation is always enforced and a sign-in never proceeds on "
            "unverified claims. Remove the setting.")
        return ID_TOKEN_VALIDATION_MODE
    log.warning(
        "AZURE_AD_ID_TOKEN_VALIDATION has an UNRECOGNISED value; it is IGNORED. "
        "ID-token validation is always enforced. Remove the setting.")
    return ID_TOKEN_VALIDATION_MODE


# Kept as a module attribute for anything that reads it; assigning to it changes nothing.
ID_TOKEN_VALIDATION = resolve_id_token_validation_mode(os.getenv("AZURE_AD_ID_TOKEN_VALIDATION"))
JWKS_TTL_SECONDS = 3600          # cached signing keys are reused for up to an hour
JWKS_REFRESH_COOLDOWN = 60       # unknown-kid (key rotation) refetch at most once a minute
# Separate backoff for a FAILED fetch attempt (Microsoft's discovery endpoint
# unreachable/erroring), security-reviewed 2026-10-19: without this, every
# request carrying an unrecognized kid during an outage triggered its own
# fresh 10s-timeout HTTP attempt with zero rate limiting -- `fetched_at` is
# only ever set on a SUCCESSFUL fetch (see _get_signing_key), so a failure
# left the cooldown gate permanently open. A login storm during a real JWKS
# outage would have hammered Microsoft's endpoint with one outbound request
# per incoming login, each held open for the full timeout. `last_attempt_at`
# tracks success OR failure and gates retries independently of `fetched_at`.
JWKS_FAILURE_COOLDOWN_SECONDS = 60
CLOCK_LEEWAY_SECONDS = 120
_jwks_cache: dict = {"keys": {}, "fetched_at": 0.0, "last_attempt_at": 0.0, "last_attempt_ok": True}
# Concurrent refresh: asyncio is single-threaded (cooperative, not parallel),
# but _fetch_jwks awaits network I/O, which yields control -- without this
# lock, two concurrent logins that both see needs_refetch=True (cold start,
# or simultaneous key-rotation discovery) each fire their own outbound
# request to Microsoft instead of one request serving both.
_jwks_fetch_lock = asyncio.Lock()
SCOPE = "openid profile email"
STATE_TTL = timedelta(minutes=10)

# Entra app-role value -> DocuAction RBAC role (see ROLE_HIERARCHY in core/security).
# Define matching app roles in the Entra app registration to drive these; until then
# first-time SSO users fall back to AZURE_AD_DEFAULT_ROLE (least privilege).
ENTRA_ROLE_MAP = {
    "admin": "admin", "Admin": "admin",
    "program_manager": "program_manager", "ProgramManager": "program_manager",
    "qalead": "qalead", "QALead": "qalead",
    "senior_analyst": "senior_analyst", "SeniorAnalyst": "senior_analyst",
    "reviewer": "reviewer", "Reviewer": "reviewer",
    "manager": "manager", "Manager": "manager",
    "contributor": "contributor", "Contributor": "contributor",
    "viewer": "viewer", "Viewer": "viewer",
}


def _configured() -> bool:
    return bool(CLIENT_ID and CLIENT_SECRET and TENANT_ID)


def _require_configured():
    if not _configured():
        raise HTTPException(503, "Azure AD SSO is not configured on this server.")


def _redirect_uri(request: Request) -> str:
    """Backend callback URL, built from the public host the user reached and forced to
    https (App Service terminates TLS at the edge, so request.url.scheme can be http).
    Must exactly match a redirect URI registered on the Entra app."""
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"https://{host}/api/auth/callback/azure"


def _make_state(redirect_uri: str, nonce: str = None) -> str:
    """Signed, expiring CSRF state — no server-side session storage needed. The
    state's nonce is also sent to Microsoft as the OIDC nonce so the returned
    ID token can be tied to this sign-in attempt."""
    payload = {
        "typ": OAUTH_STATE,
        "nonce": nonce or _secrets.token_urlsafe(16),
        "ru": redirect_uri,
        "exp": datetime.utcnow() + STATE_TTL,
    }
    return mint(payload, settings.SECRET_KEY, OAUTH_STATE)


def _check_state(state: str) -> dict:
    try:
        return decode_for_purpose(state, settings.SECRET_KEY, OAUTH_STATE)
    except TokenPurposeError:
        raise HTTPException(400, "Invalid SSO state.")
    except JWTError:
        raise HTTPException(400, "Invalid or expired SSO state.")


class IdTokenError(Exception):
    """The Microsoft ID token failed validation. `reason` is a short, value-free
    code that is safe to log; `status` is the HTTP status used when enforcing."""

    def __init__(self, reason: str, status: int = 403):
        super().__init__(reason)
        self.reason = reason
        self.status = status


#: Every reason code validate_id_token can raise. The rejection log line is looked
#: up here, whole, so the line is one of these fixed sentences and nothing else:
#: no part of a token, a claim or an exception message can be formatted into it.
ID_TOKEN_REJECTION_REASONS = (
    "malformed", "bad_alg", "no_kid", "unknown_kid", "jwks_unavailable",
    "invalid_jwterror", "invalid_expiredsignatureerror", "invalid_jwtclaimserror",
    "tid_mismatch", "nonce_mismatch",
)
_REJECTION_LOG_LINES = {
    reason: "Azure ID token validation failed: reason=" + reason + " mode=" + ID_TOKEN_VALIDATION_MODE
    for reason in ID_TOKEN_REJECTION_REASONS
}
_REJECTION_LOG_LINE_UNLISTED = ("Azure ID token validation failed: reason=unlisted mode="
                                + ID_TOKEN_VALIDATION_MODE)


def _issuer() -> str:
    return f"{AUTHORITY}/v2.0"


async def _fetch_jwks() -> list:
    """Download the tenant's signing keys (the JWKS published by Microsoft)."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{AUTHORITY}/discovery/v2.0/keys")
        resp.raise_for_status()
        return list(resp.json().get("keys") or [])
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("Azure JWKS fetch failed: %s", type(e).__name__)
        raise IdTokenError("jwks_unavailable", 502) from e


async def _get_signing_key(kid: str) -> dict:
    """Signing key for `kid`: cached for JWKS_TTL_SECONDS; an unknown kid (key
    rotation) triggers one refetch, rate limited by JWKS_REFRESH_COOLDOWN.

    Security-reviewed cache policy (2026-10-19, CodeRabbit + independent
    review on PR #150, same finding from both):

    1. A failed fetch is rate limited too (JWKS_FAILURE_COOLDOWN_SECONDS),
       independently of the success path. `fetched_at` only ever advances on
       a successful fetch (so a stale cache is never mistaken for a fresh
       one); `last_attempt_ok`/`last_attempt_at` record the outcome of every
       attempt, success or failure. Without this, `fetched_at` never moving
       on failure meant every later request re-attempted immediately -- an
       outage at Microsoft's discovery endpoint would have turned every
       incoming login into its own unthrottled outbound HTTP call.
    2. Concurrent refresh is serialized by `_jwks_fetch_lock` with a
       double-check inside it, so simultaneous cold-start logins share one
       fetch rather than each firing their own.
    3. A FAILED refetch falls back to an already-cached key for the
       requested `kid`, even past JWKS_TTL_SECONDS, rather than failing
       every sign-in closed for the cooldown's duration: a key Microsoft
       published in the past does not stop being cryptographically valid
       just because our cache's refresh window missed its deadline, and a
       short outage must not be equivalent to "every session is now
       unverifiable". This is bounded, not indefinite retention: the stale
       key is used only while fetch attempts are actively failing, and the
       very next successful fetch (at the next cooldown-respecting attempt)
       replaces the whole key set, including dropping any kid Microsoft has
       genuinely revoked in the meantime. A kid with NO prior successful
       fetch to fall back on still fails closed with jwks_unavailable --
       this never accepts a kid-bearing token whose key was never actually
       verified against Microsoft at least once.
    """
    def _stale_key_or_none() -> dict | None:
        return _jwks_cache["keys"].get(kid)

    async def _refetch_locked() -> None:
        async with _jwks_fetch_lock:
            # Re-check inside the lock: another coroutine may have already
            # fetched (or failed) while this one waited to acquire it --
            # without this, the lock would only serialize the HTTP calls,
            # not avoid making the extra ones.
            inner_age = time.monotonic() - _jwks_cache["fetched_at"]
            if kid in _jwks_cache["keys"] and inner_age < JWKS_TTL_SECONDS:
                return
            in_cooldown = (not _jwks_cache["last_attempt_ok"]
                          and (time.monotonic() - _jwks_cache["last_attempt_at"]) < JWKS_FAILURE_COOLDOWN_SECONDS)
            if in_cooldown:
                return  # caller falls back to a stale key, or raises unknown_kid/jwks_unavailable
            if _jwks_cache["fetched_at"] == 0.0 or inner_age >= JWKS_REFRESH_COOLDOWN:
                _jwks_cache["last_attempt_at"] = time.monotonic()
                try:
                    keys = await _fetch_jwks()
                except IdTokenError:
                    _jwks_cache["last_attempt_ok"] = False
                    return  # caller decides: stale key fallback, or raise
                _jwks_cache["keys"] = {k["kid"]: k for k in keys if k.get("kid")}
                _jwks_cache["fetched_at"] = time.monotonic()
                _jwks_cache["last_attempt_at"] = _jwks_cache["fetched_at"]
                _jwks_cache["last_attempt_ok"] = True

    age = time.monotonic() - _jwks_cache["fetched_at"]
    if kid in _jwks_cache["keys"] and age < JWKS_TTL_SECONDS:
        return _jwks_cache["keys"][kid]
    if _jwks_cache["fetched_at"] == 0.0 or age >= JWKS_REFRESH_COOLDOWN:
        await _refetch_locked()
    key = _jwks_cache["keys"].get(kid)
    if key is not None:
        return key  # fresh (just refetched) or a stale-but-previously-valid fallback
    if not _jwks_cache["last_attempt_ok"]:
        raise IdTokenError("jwks_unavailable", 502)
    raise IdTokenError("unknown_kid")


async def validate_id_token(id_token: str, expected_nonce: str = None) -> dict:
    """Fully validate a Microsoft ID token and return its claims.

    Checks: RS256 only (alg=none / HS* rejected), signature against the tenant JWKS,
    iss == the tenant v2.0 issuer, aud == this client id, exp/nbf (with a small
    leeway), tid == the configured tenant, and the nonce when one is expected.
    Raises IdTokenError on any failure."""
    try:
        # The ONLY unverified read: two header strings, used to refuse early and to
        # pick which tenant key to verify with. Nothing else from the unverified
        # token is available here, and no claim is read until verification passes.
        alg, kid = unverified_alg_and_kid(id_token)
    except JWTError:
        raise IdTokenError("malformed")
    if alg != "RS256":
        raise IdTokenError("bad_alg")
    if not kid:
        raise IdTokenError("no_kid")
    key = await _get_signing_key(kid)
    try:
        # RS256 is the only algorithm decode_rs256_jwk verifies; the JWKS entry is
        # turned into an RSA public-key object first (kty must be RSA, >= 2048 bits,
        # no private members), so it can never be used as an HMAC secret.
        claims = decode_rs256_jwk(
            id_token, key, audience=CLIENT_ID, issuer=_issuer(),
            leeway=CLOCK_LEEWAY_SECONDS, require=("exp", "iss", "aud", "sub"),
        )
    except JWTError as e:
        raise IdTokenError("invalid_" + type(e).__name__.lower())
    if claims.get("tid") != TENANT_ID:
        raise IdTokenError("tid_mismatch")
    if expected_nonce is not None and not hmac.compare_digest(
            str(claims.get("nonce") or ""), str(expected_nonce)):
        raise IdTokenError("nonce_mismatch")
    return claims


def _map_role(claims: dict) -> str:
    """Highest-privilege DocuAction role among the Entra 'roles' claim, else the
    configured default. Never elevates an EXISTING user (handled by the caller)."""
    best, best_level = None, -1
    for r in (claims.get("roles") or []):
        mapped = ENTRA_ROLE_MAP.get(r)
        if mapped and ROLE_HIERARCHY.get(mapped, 0) > best_level:
            best, best_level = mapped, ROLE_HIERARCHY.get(mapped, 0)
    if best:
        return best
    return DEFAULT_ROLE if DEFAULT_ROLE in ROLE_HIERARCHY else "viewer"


@router.get("/api/auth/sso/status", tags=["Auth"])
async def sso_status():
    """Whether Entra SSO is usable on THIS server. Public and unauthenticated —
    the sign-in page must be able to ask before anyone has a token.

    LOGIN-007: the login page had no "Sign in with Microsoft" control at all, so
    the case could not pass. It cannot simply be added unconditionally either:
    the initiation route 503s when AZURE_AD_* is unset, and a button that always
    fails is worse than no button. The page asks here and shows the control only
    where SSO actually works.

    Deliberately returns nothing but a boolean and a provider name. Client ids
    and tenant ids are not secrets, but an unauthenticated endpoint has no
    reason to hand out the tenant's identifiers.
    """
    return {"enabled": _configured(), "provider": "microsoft" if _configured() else None}


@router.get("/api/auth/login/azure", tags=["Auth"])
async def login_azure(request: Request):
    """Kick off Entra sign-in — redirect the browser to Microsoft."""
    _require_configured()
    redirect_uri = _redirect_uri(request)
    nonce = _secrets.token_urlsafe(16)
    params = {
        "client_id": CLIENT_ID,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": SCOPE,
        "state": _make_state(redirect_uri, nonce),
        "nonce": nonce,
        "prompt": "select_account",
    }
    return RedirectResponse(f"{AUTHORITY}/oauth2/v2.0/authorize?{urlencode(params)}", status_code=307)


@router.get("/api/auth/callback/azure", tags=["Auth"])
async def callback_azure(
    request: Request,
    db: AsyncSession = Depends(get_db),
    code: str = Query(default=None),
    state: str = Query(default=None),
    error: str = Query(default=None),
    error_description: str = Query(default=None),
):
    """Handle the Microsoft redirect: validate state, exchange code, resolve/create the
    local user, mint the SAME JWT as password login, hand it to the frontend."""
    _require_configured()
    if error:
        raise HTTPException(400, f"Microsoft sign-in failed: {error_description or error}")
    if not code or not state:
        raise HTTPException(400, "Missing authorization code or state.")
    st = _check_state(state)
    redirect_uri = st.get("ru") or _redirect_uri(request)

    token_url = f"{AUTHORITY}/oauth2/v2.0/token"
    form = {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "scope": SCOPE,
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(token_url, data=form)
    except httpx.HTTPError as e:
        logger.warning("Azure token endpoint unreachable: %s", e)
        raise HTTPException(502, "Could not reach Microsoft to complete sign-in.")
    if resp.status_code != 200:
        logger.warning("Azure token exchange failed: %s %s", resp.status_code, resp.text[:300])
        raise HTTPException(400, "Microsoft token exchange failed.")

    id_token = resp.json().get("id_token")
    if not id_token:
        raise HTTPException(400, "No ID token returned by Microsoft.")
    # The id_token arrives directly from Microsoft's token endpoint over TLS in the
    # confidential (client-secret) code flow. It is nevertheless validated in full
    # (signature, iss, aud, exp/nbf, tid, nonce), and the sign-in proceeds ONLY on
    # the claims validate_id_token returns. There is no other source of claims and
    # no setting that changes this: a failure ends the request here, before any
    # database read or write and before any token is minted.
    try:
        claims = await validate_id_token(id_token, st.get("nonce"))
    except IdTokenError as e:
        # Stable log signature. The whole line is a fixed sentence chosen by reason
        # code; a code that is not on the list is logged as reason=unlisted.
        logger.warning(_REJECTION_LOG_LINES.get(e.reason, _REJECTION_LOG_LINE_UNLISTED))
        raise HTTPException(e.status, "ID token validation failed.")

    email = (claims.get("preferred_username") or claims.get("email") or claims.get("upn") or "").strip().lower()
    if not email:
        raise HTTPException(400, "Microsoft account has no email/UPN claim.")
    name = claims.get("name") or email.split("@")[0]

    # Link by email: an existing password user with the same email is reused (no
    # duplicate account), otherwise a local account is provisioned on first SSO login.
    result = await db.execute(select(User).where(func.lower(User.email) == email))
    user = result.scalar_one_or_none()
    created = False
    if user is None:
        # is_verified/status exist on the hardened User model but not on older branches;
        # set them only when the column is present so this module stays portable (on a
        # model without them the account is simply active by default).
        _extra = {k: v for k, v in (("is_verified", True), ("status", "active")) if hasattr(User, k)}
        user = User(
            email=email,
            password_hash=hash_password(_secrets.token_urlsafe(32)),  # random, unusable — SSO-only
            full_name=name,
            role=_map_role(claims),
            is_active=True,
            **_extra,
        )
        db.add(user)
        created = True
    elif name and not user.full_name:
        user.full_name = name       # backfill only; never override an existing role via SSO
    user.last_active_at = datetime.utcnow()
    await db.commit()
    await db.refresh(user)

    logger.info("Azure SSO login: %s (%s, role=%s)", email, "new" if created else "existing", user.role)

    await wait_out_revocation_second(user)
    tokens = create_token_pair(str(user.id), user.role, user.email)
    # Deliver the token to the frontend via URL fragment (not query) so it never lands
    # in server logs or Referer headers. Frontend wiring to read it is a follow-up
    # (frontend was intentionally not modified here).
    fragment = urlencode({
        "access_token": tokens["access_token"],
        "token_type": tokens["token_type"],
        "expires_in": tokens["expires_in"],
        "new_user": "1" if created else "0",
    })
    return RedirectResponse(f"{POST_LOGIN_REDIRECT}#{fragment}", status_code=302)

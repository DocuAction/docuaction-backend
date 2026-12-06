"""Token purpose per validation profile (RFC 8725 s3.12).

Every application-issued token names one purpose, and every consumer accepts
exactly one. This file is the matrix: each purpose presented to each consumer,
with a positive control per consumer.

Everything runs without a database. Identities are synthetic (``*.test.local``)
and the signing key is the test key from tests/conftest.py. Presented tokens are
built BY HAND (base64 + hmac), never through the application's mint functions,
so a mint-side defect cannot hide a verify-side one; section 4 then repeats the
matrix with the application's own mint functions.

Sections
  1. The profile check itself (app.core.token_purpose).
  2. Bearer consumers: dependencies, HTTP routes, rate-limit identity, tenant.
  3. Single-purpose endpoints: refresh, verify-email, reset-password, SSO state.
  4. Tokens from the application's own mint functions against every consumer.
  5. Sign-in workflow, audit records and rejection logging.
  6. Structure: every decode in app/ goes through a purpose profile.
"""
import ast
import base64
import hashlib
import hmac
import json
import logging
import pathlib
import re
import time
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request

from app.api import azure_auth_routes as sso
from app.api import password_reset as reset_api
from app.api import routes as auth_api
from app.core import security
from app.core import token_purpose as tp
from app.core.config import settings
from app.core.database import get_db
from app.core.jwt_codec import JWTClaimsError, JWTError
from app.core.rate_limiter import RateLimitMiddleware
from app.core.tenant import DEFAULT_TENANT, get_tenant_id_from_token
from app.main import app

OTHER_KEY = "o" * 64
STRONG_PASSWORD = "Str0ng!Passw0rd#2026"


# -- hand-rolled minting ---------------------------------------------------------

def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _seg(obj) -> str:
    return _b64(json.dumps(obj, separators=(",", ":")).encode())


def _hs(claims, key=None) -> str:
    """An HS256 token built without any JWT library."""
    key = settings.SECRET_KEY if key is None else key
    key = key.encode() if isinstance(key, str) else key
    head = _seg({"alg": "HS256", "typ": "JWT"})
    body = _seg(claims)
    sig = hmac.new(key, f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(sig)}"


def _now() -> int:
    return int(time.time())


# -- synthetic user and session stubs -------------------------------------------

class _User:
    def __init__(self, role="reviewer", tenant="default"):
        self.id = str(uuid.uuid4())
        self.email = f"{role}-{self.id[:8]}@test.local"
        self.role = role
        self.full_name = role
        self.company = ""
        self.plan = "enterprise"
        self.tenant_id = tenant
        self.is_active = True
        self.is_verified = True
        self.status = "active"
        self.tokens_revoked_at = None
        self.allowed_modules = []
        self.password_hash = "synthetic-hash-" + self.id[:8]
        self.created_at = datetime(2026, 1, 1)
        self.updated_at = None
        self.last_active_at = None


class _Result:
    def __init__(self, user):
        self._user = user

    def scalar_one_or_none(self):
        return self._user

    def scalar(self):
        return None

    def scalars(self):
        return self

    def all(self):
        return []

    def first(self):
        return None

    def mappings(self):
        return self

    def __iter__(self):
        return iter(())


class _Session:
    """Resolves a user lookup against a dict using the statement's own bound
    parameter, so WHICH user comes back is decided by the token's ``sub`` (or the
    submitted email), as in production. Everything added is kept in ``added``,
    which may be shared between sessions."""

    def __init__(self, users, added=None):
        self.users = users
        self.added = [] if added is None else added

    async def execute(self, stmt, *a, **k):
        try:
            params = list(stmt.compile().params.values())
        except Exception:
            params = []
        for value in params:
            if str(value) in self.users:
                return _Result(self.users[str(value)])
        return _Result(None)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def refresh(self, *a, **k):
        return None

    async def flush(self):
        return None

    async def close(self):
        return None

    async def get(self, *a, **k):
        return None


def _creds(token):
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _request(token, path="/api/x", method="GET"):
    return Request({"type": "http", "method": method, "path": path, "query_string": b"",
                    "client": ("127.0.0.1", 1), "server": ("testserver", 80), "scheme": "http",
                    "headers": [(b"authorization", f"Bearer {token}".encode())]})


# -- the presented tokens ---------------------------------------------------------
# name -> claims. Every one is correctly signed with the application key, is
# unexpired and (except oauth_state) names the SAME synthetic user, so purpose is
# the only thing that differs between a row that is accepted and one that is not.

def _presented_claims(user):
    base = {"sub": user.id, "role": user.role, "tenant_id": "tenant_claimed",
            "exp": _now() + 600, "iat": _now() - 1, "jti": str(uuid.uuid4())}
    link = {"sub": user.id, "email": user.email, "jti": str(uuid.uuid4())}
    return {
        # the six purposes the application issues
        "access": dict(base, type="access"),
        "refresh": dict(base, type="refresh", exp=_now() + 7 * 86400),
        "password_reset": dict(link, type="password_reset", exp=_now() + 3600,
                               pwf=reset_api._pw_fingerprint(user.password_hash)),
        "invitation": dict(link, type="password_reset", exp=_now() + 72 * 3600,
                           pwf=reset_api._pw_fingerprint(user.password_hash)),
        "email_verification": dict(
            link, type="email_verification", exp=_now() + 86400,
            vfp=auth_api._verification_fingerprint(user.id, user.password_hash, False)),
        "oauth_state": {"typ": "oauth_state", "nonce": "N-synthetic",
                        "ru": "https://api.example.test/api/auth/callback/azure",
                        "exp": _now() + 600},
        "self_test": dict(base, type="self_test"),
        "legacy_access": dict(base, type="legacy_access"),
        # no purpose, or one that is not recognised
        "purpose_absent": dict(base),
        "purpose_unknown": dict(base, type="session"),
        "purpose_empty": dict(base, type=""),
        "purpose_null": dict(base, type=None),
        "purpose_wrong_case": dict(base, type="Access"),
        "purpose_padded": dict(base, type="access "),
        "purpose_list": dict(base, type=["access"]),
        "purpose_number": dict(base, type=1),
        "purpose_bool": dict(base, type=True),
        "purpose_object": dict(base, type={"access": True}),
        # the purpose under the other profile family's claim name
        "purpose_in_other_claim": dict(base, typ="access"),
        # one token that names a purpose in both claim names
        "access_and_state": dict(base, type="access", typ="oauth_state", nonce="N",
                                 ru="https://api.example.test/api/auth/callback/azure"),
        "refresh_and_state": dict(base, type="refresh", typ="oauth_state", nonce="N",
                                  ru="https://api.example.test/api/auth/callback/azure"),
    }


PRESENTED = sorted(_presented_claims(_User()))
ISSUED = ["access", "refresh", "password_reset", "invitation", "email_verification",
          "oauth_state", "self_test", "legacy_access"]


def _presented(user, name):
    return _hs(_presented_claims(user)[name])


def _only(*accepted):
    """(name, accepted?) for every presented token."""
    return [(name, name in accepted) for name in PRESENTED]


def test_the_matrix_covers_every_issued_purpose():
    assert set(ISSUED) <= set(PRESENTED)
    assert {tp.ACCESS, tp.REFRESH, tp.PASSWORD_RESET, tp.EMAIL_VERIFICATION,
            tp.OAUTH_STATE, tp.SELF_TEST, tp.LEGACY_ACCESS} == set(tp.PURPOSES)
    assert len(set(tp.PURPOSES)) == len(tp.PURPOSES) == 7


# ═══ 1. The profile check itself ════════════════════════════════════════════════

PROFILE_ACCEPTS = {
    tp.ACCESS: {"access"},
    tp.REFRESH: {"refresh"},
    tp.PASSWORD_RESET: {"password_reset", "invitation"},
    tp.EMAIL_VERIFICATION: {"email_verification"},
    tp.OAUTH_STATE: {"oauth_state"},
    tp.SELF_TEST: {"self_test"},
    tp.LEGACY_ACCESS: {"legacy_access"},
}


@pytest.mark.parametrize("purpose", sorted(PROFILE_ACCEPTS))
@pytest.mark.parametrize("name", PRESENTED)
def test_profile_accepts_only_its_own_purpose(purpose, name):
    claims = _presented_claims(_User())[name]
    token = _hs(claims)
    if name in PROFILE_ACCEPTS[purpose]:
        assert tp.decode_for_purpose(token, settings.SECRET_KEY, purpose) == claims
    else:
        with pytest.raises(tp.TokenPurposeError) as ei:
            tp.decode_for_purpose(token, settings.SECRET_KEY, purpose)
        assert ei.value.expected == purpose
        assert isinstance(ei.value, JWTClaimsError)


def test_no_presented_token_satisfies_two_profiles():
    user = _User()
    for name in PRESENTED:
        token = _presented(user, name)
        accepted = []
        for purpose in tp.PURPOSES:
            try:
                tp.decode_for_purpose(token, settings.SECRET_KEY, purpose)
                accepted.append(purpose)
            except JWTError:
                pass
        assert len(accepted) <= 1, (name, accepted)
        assert (len(accepted) == 1) == (name in ISSUED), (name, accepted)


@pytest.mark.parametrize("purpose", sorted(PROFILE_ACCEPTS))
def test_profile_still_rejects_a_bad_signature_and_an_expired_token(purpose):
    user = _User()
    name = sorted(PROFILE_ACCEPTS[purpose])[0]
    claims = _presented_claims(user)[name]
    for token in (_hs(claims, OTHER_KEY), _hs(dict(claims, exp=_now() - 5)),
                  _hs({k: v for k, v in claims.items() if k != "exp"}),
                  _hs(dict(claims, aud="other-service")),
                  f"{_seg({'alg': 'none', 'typ': 'JWT'})}.{_seg(claims)}.",
                  "not.a.jwt"):
        with pytest.raises(JWTError) as ei:
            tp.decode_for_purpose(token, settings.SECRET_KEY, purpose)
        assert not isinstance(ei.value, tp.TokenPurposeError)


@pytest.mark.parametrize("purpose", [tp.ACCESS, tp.REFRESH, tp.PASSWORD_RESET,
                                     tp.EMAIL_VERIFICATION])
@pytest.mark.parametrize("sub", ["absent", "empty"])
def test_user_bound_profile_requires_a_subject(purpose, sub):
    user = _User()
    name = sorted(PROFILE_ACCEPTS[purpose])[0]
    claims = _presented_claims(user)[name]
    claims = {k: v for k, v in claims.items() if k != "sub"} if sub == "absent" \
        else dict(claims, sub="")
    with pytest.raises(JWTError) as ei:
        tp.decode_for_purpose(_hs(claims), settings.SECRET_KEY, purpose)
    assert not isinstance(ei.value, tp.TokenPurposeError)


@pytest.mark.parametrize("bad", ["", None, "ACCESS", "any", "*", 1, ["access"], object()])
def test_an_unknown_profile_name_accepts_nothing(bad):
    user = _User()
    for name in PRESENTED:
        with pytest.raises(JWTError):
            tp.decode_for_purpose(_presented(user, name), settings.SECRET_KEY, bad)
    with pytest.raises(JWTError):
        tp.mint({"sub": "u", "exp": _now() + 60}, settings.SECRET_KEY, bad)


def test_decode_requires_a_purpose_argument():
    with pytest.raises(TypeError):
        tp.decode_for_purpose(_presented(_User(), "access"), settings.SECRET_KEY)


def _claims_of(token):
    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def test_mint_stamps_the_profile_claim_and_overrides_a_caller_value():
    exp = _now() + 60
    token = tp.mint({"sub": "u", "type": "refresh", "exp": exp}, settings.SECRET_KEY, tp.ACCESS)
    assert _claims_of(token) == {"sub": "u", "type": "access", "exp": exp}
    token = tp.mint({"nonce": "n", "exp": exp}, settings.SECRET_KEY, tp.OAUTH_STATE)
    assert _claims_of(token) == {"nonce": "n", "exp": exp, "typ": "oauth_state"}
    with pytest.raises(JWTError):
        tp.mint({"sub": "u", "typ": "oauth_state", "exp": exp}, settings.SECRET_KEY, tp.ACCESS)
    with pytest.raises(JWTError):
        tp.mint({"type": "access", "exp": exp}, settings.SECRET_KEY, tp.OAUTH_STATE)
    with pytest.raises(TypeError):
        tp.mint({"sub": "u", "exp": exp}, settings.SECRET_KEY)


@pytest.mark.parametrize("name,category", [
    ("refresh", "refresh"), ("password_reset", "password_reset"),
    ("email_verification", "email_verification"), ("oauth_state", "oauth_state"),
    ("self_test", "self_test"), ("legacy_access", "legacy_access"),
    ("purpose_absent", "missing"),
    ("purpose_unknown", "unrecognised"), ("purpose_wrong_case", "unrecognised"),
    ("purpose_list", "unrecognised"), ("purpose_null", "unrecognised"),
    ("purpose_in_other_claim", "unrecognised"), ("access_and_state", "ambiguous"),
])
def test_rejection_reports_a_category_never_the_claim_value(name, category):
    with pytest.raises(tp.TokenPurposeError) as ei:
        tp.decode_for_purpose(_presented(_User(), name), settings.SECRET_KEY, tp.ACCESS)
    assert ei.value.presented == category
    assert ei.value.presented in tp.PRESENTED_CATEGORIES


# ═══ 2. Bearer consumers ════════════════════════════════════════════════════════

VIEWER_ROUTE = "/api/tefca/rce/delivery-jobs"       # floor: viewer (require_role)
ADMIN_ROUTE = "/api/admin/health"                   # floor: admin  (require_role)
ME_ROUTE = "/api/auth/me"                           # get_current_user


@pytest.fixture
def http(client):
    """An HTTP caller against the real app with the user table stubbed. Rows the
    application adds (audit records) from every request are in ``call.added``."""
    users, added = {}, []

    async def _override():
        yield _Session(users, added)

    app.dependency_overrides[get_db] = _override
    from app.core import rate_limiter as rl

    def call(method, path, token=None, **kw):
        # One client address is shared by every request here, and a request whose
        # token is not an access token is limited per address: start each call with
        # empty windows so the limiter (which still runs) never answers for the route.
        rl._request_log.clear()
        rl._burst_log.clear()
        if token is not None:
            kw.setdefault("headers", {})["Authorization"] = f"Bearer {token}"
        return client.request(method, path, **kw)

    call.users, call.added = users, added
    yield call
    app.dependency_overrides.pop(get_db, None)


def _bearer_dependencies():
    return {
        "get_current_user": security.get_current_user,
        "require_role": security.require_role("viewer"),
    }


@pytest.mark.parametrize("dep", ["get_current_user", "require_role"])
@pytest.mark.parametrize("name,accepted", _only("access"))
async def test_bearer_dependency_accepts_only_access(dep, name, accepted):
    user = _User("admin")
    call = _bearer_dependencies()[dep]
    db = _Session({user.id: user})
    if accepted:
        assert await call(creds=_creds(_presented(user, name)), db=db) is user
        return
    with pytest.raises(HTTPException) as ei:
        await call(creds=_creds(_presented(user, name)), db=db)
    assert ei.value.status_code == 401
    assert ei.value.detail == "Invalid or expired token"


@pytest.mark.parametrize("name,accepted", _only("access"))
async def test_audited_role_dependency_accepts_only_access(name, accepted):
    user = _User("admin")
    db = _Session({user.id: user})
    dep = security.require_role_audited("reviewer", resource_type="report")
    token = _presented(user, name)
    if accepted:
        assert await dep(request=_request(token), creds=_creds(token), db=db) is user
        return
    with pytest.raises(HTTPException) as ei:
        await dep(request=_request(token), creds=_creds(token), db=db)
    assert ei.value.status_code == 401
    assert db.added == []


async def test_denied_access_record_names_the_actor_only_for_an_access_token():
    """The role-floor denial record resolves its actor through the access profile
    too, so the row is the same as before for a genuine caller."""
    viewer = _User("viewer")
    db = _Session({viewer.id: viewer})
    dep = security.require_role_audited("admin", resource_type="report")
    token = _presented(viewer, "access")
    with pytest.raises(HTTPException) as ei:
        await dep(request=_request(token, "/api/reports/x"), creds=_creds(token), db=db)
    assert ei.value.status_code == 403
    assert len(db.added) == 1
    row = db.added[0]
    assert row.user_id == viewer.id and row.outcome == "blocked"
    assert row.details["required_role"] == "admin" and row.details["current_role"] == "viewer"
    assert token not in json.dumps(row.details)


@pytest.mark.parametrize("path", [VIEWER_ROUTE, ADMIN_ROUTE, ME_ROUTE])
@pytest.mark.parametrize("name,accepted", _only("access"))
def test_http_bearer_route_accepts_only_access(http, path, name, accepted):
    admin = _User("admin")
    http.users[admin.id] = admin
    r = http("GET", path, _presented(admin, name))
    if accepted:
        assert r.status_code not in (401, 403), (path, r.status_code, r.text[:200])
    else:
        assert r.status_code == 401, (path, name, r.status_code, r.text[:200])
        assert admin.email not in r.text


def test_http_rejection_is_indistinguishable_from_any_other_invalid_token(http):
    """Same status and same body whichever purpose was presented, and the same as
    a token that fails its signature: the response does not say why."""
    admin = _User("admin")
    http.users[admin.id] = admin
    reference = http("GET", ME_ROUTE, _hs(_presented_claims(admin)["access"], OTHER_KEY))
    assert reference.status_code == 401

    def shape(response):
        body = response.json()
        return {k: v for k, v in body.items()
                if k not in ("request_id", "correlation_id", "timestamp")}

    for name in PRESENTED:
        if name == "access":
            continue
        r = http("GET", ME_ROUTE, _presented(admin, name))
        assert r.status_code == 401 and shape(r) == shape(reference), (name, r.text[:200])


@pytest.mark.parametrize("name,accepted", _only("access"))
def test_rate_limit_identity_comes_only_from_an_access_token(name, accepted):
    user = _User("admin")
    identity, tier = RateLimitMiddleware(app)._extract_identity(
        _request(_presented(user, name)))
    if accepted:
        assert identity == f"user:{user.id}" and tier != "free"
    else:
        assert identity.startswith("ip:") and tier == "free", (name, identity, tier)


@pytest.mark.parametrize("name,accepted", _only("access"))
def test_tenant_claim_is_read_only_from_an_access_token(name, accepted):
    user = _User("admin")
    got = get_tenant_id_from_token(_request(_presented(user, name)))
    assert got == ("tenant_claimed" if accepted else DEFAULT_TENANT), (name, got)


def test_application_decode_is_the_access_profile_and_takes_no_purpose():
    with pytest.raises(TypeError):
        security.decode_token(_presented(_User(), "refresh"), "refresh")
    with pytest.raises(TypeError):
        security.decode_token(_presented(_User(), "refresh"), purpose="refresh")
    _application_decode_accepts_only_access()


def _application_decode_accepts_only_access():
    user = _User()
    assert security.decode_token(_presented(user, "access"))["sub"] == user.id
    for name in PRESENTED:
        if name == "access":
            continue
        with pytest.raises(HTTPException) as ei:
            security.decode_token(_presented(user, name))
        assert ei.value.status_code == 401


# -- RBAC, account state and revocation are still decided after the purpose check --

async def test_access_token_role_floor_still_uses_the_database_role():
    viewer = _User("viewer")
    token = _hs(dict(_presented_claims(viewer)["access"], role="admin"))
    with pytest.raises(HTTPException) as ei:
        await security.require_role("admin")(creds=_creds(token), db=_Session({viewer.id: viewer}))
    assert ei.value.status_code == 403
    assert await security.require_role("viewer")(
        creds=_creds(token), db=_Session({viewer.id: viewer})) is viewer


async def test_access_token_for_a_disabled_or_revoked_account_is_still_denied():
    disabled = _User("admin")
    disabled.is_active = False
    revoked = _User("admin")
    revoked.tokens_revoked_at = datetime.utcnow() + timedelta(seconds=30)
    for user, status in ((disabled, 403), (revoked, 401)):
        for dep in _bearer_dependencies().values():
            with pytest.raises(HTTPException) as ei:
                await dep(creds=_creds(_presented(user, "access")), db=_Session({user.id: user}))
            assert ei.value.status_code == status


async def test_access_token_resolves_only_its_own_subject():
    a, b = _User("reviewer", tenant="tenant_a"), _User("admin", tenant="tenant_b")
    db = _Session({a.id: a, b.id: b})
    assert await security.get_current_user(creds=_creds(_presented(a, "access")), db=db) is a
    assert await security.get_current_user(creds=_creds(_presented(b, "access")), db=db) is b
    with pytest.raises(HTTPException) as ei:
        await security.require_role("admin")(creds=_creds(_presented(a, "access")), db=db)
    assert ei.value.status_code == 403


# ═══ 3. Single-purpose endpoints ════════════════════════════════════════════════

# -- refresh ---------------------------------------------------------------------

@pytest.mark.parametrize("name,accepted", _only("refresh"))
async def test_refresh_accepts_only_refresh(name, accepted):
    user = _User("reviewer")
    db = _Session({user.id: user})
    if accepted:
        pair = await security.refresh_access_token(_presented(user, name), db)
        assert tp.decode_for_purpose(pair["access_token"], settings.SECRET_KEY, tp.ACCESS)["sub"] == user.id
        assert tp.decode_for_purpose(pair["refresh_token"], settings.SECRET_KEY, tp.REFRESH)["sub"] == user.id
        return
    with pytest.raises(HTTPException) as ei:
        await security.refresh_access_token(_presented(user, name), db)
    assert ei.value.status_code == 400 and ei.value.detail == "Not a refresh token"


@pytest.mark.parametrize("name,accepted", _only("refresh"))
def test_http_refresh_accepts_only_refresh(http, name, accepted):
    user = _User("reviewer")
    http.users[user.id] = user
    r = http("POST", "/api/auth/refresh", json={"refresh_token": _presented(user, name)})
    if accepted:
        assert r.status_code == 200 and r.json()["access_token"] and r.json()["refresh_token"]
    else:
        assert r.status_code == 400, (name, r.status_code, r.text[:200])
        assert "access_token" not in r.text


async def test_refresh_keeps_its_other_failures():
    user = _User("reviewer")
    claims = _presented_claims(user)["refresh"]
    for token in (_hs(claims, OTHER_KEY), _hs(dict(claims, exp=_now() - 5)), "not.a.jwt"):
        with pytest.raises(HTTPException) as ei:
            await security.refresh_access_token(token, _Session({user.id: user}))
        assert ei.value.status_code == 401
    with pytest.raises(HTTPException) as ei:      # unknown subject
        await security.refresh_access_token(_hs(claims), _Session({}))
    assert ei.value.status_code == 401
    user.is_active = False
    with pytest.raises(HTTPException) as ei:
        await security.refresh_access_token(_hs(claims), _Session({user.id: user}))
    assert ei.value.status_code == 403
    user.is_active, user.tokens_revoked_at = True, datetime.utcnow() + timedelta(seconds=30)
    with pytest.raises(HTTPException) as ei:
        await security.refresh_access_token(_hs(claims), _Session({user.id: user}))
    assert ei.value.status_code == 401


# -- email verification ----------------------------------------------------------

def _unverified_user():
    user = _User("pending")
    user.is_verified, user.is_active, user.status = False, False, "pending_verification"
    return user


@pytest.mark.parametrize("name,accepted", _only("email_verification"))
def test_http_verify_email_accepts_only_email_verification(http, name, accepted):
    user = _unverified_user()
    http.users[user.id] = user
    r = http("POST", "/api/auth/verify-email", json={"token": _presented(user, name)})
    actions = [getattr(row, "action", None) for row in http.added]
    if accepted:
        assert r.status_code == 200, r.text[:200]
        assert user.is_verified is True
        assert actions == ["email_verified"]
    else:
        assert r.status_code == 400, (name, r.status_code, r.text[:200])
        assert user.is_verified is False and user.status == "pending_verification"
        assert actions == ["email_verification_failed"]
        row = http.added[0]
        assert row.details["reason"] == "wrong_token_purpose" and row.outcome == "failure"
        assert row.user_id is None and user.email not in json.dumps(row.details)


def test_http_verify_email_link_is_still_single_use(http):
    user = _unverified_user()
    http.users[user.id] = user
    token = _presented(user, "email_verification")
    assert http("POST", "/api/auth/verify-email", json={"token": token}).status_code == 200
    assert http("POST", "/api/auth/verify-email", json={"token": token}).status_code == 400


# -- password reset and invitation (one profile, one endpoint) --------------------

@pytest.mark.parametrize("name,accepted", _only("password_reset", "invitation"))
def test_http_reset_password_accepts_only_password_reset(http, name, accepted):
    user = _User("reviewer")
    before = user.password_hash
    http.users[user.id] = user
    r = http("POST", "/api/auth/reset-password",
             json={"token": _presented(user, name), "new_password": STRONG_PASSWORD})
    statuses = [row.details.get("status") for row in http.added
                if getattr(row, "action", None) == "password_reset"]
    if accepted:
        assert r.status_code == 200, r.text[:200]
        assert user.password_hash != before
        assert security.verify_password(STRONG_PASSWORD, user.password_hash)
        assert user.tokens_revoked_at is not None
        assert statuses == ["success"]
    else:
        assert r.status_code == 400, (name, r.status_code, r.text[:200])
        assert user.password_hash == before and user.tokens_revoked_at is None
        assert statuses == ["invalid_token"]
        assert user.email not in json.dumps(http.added[0].details)


def test_http_reset_link_is_still_single_use(http):
    user = _User("reviewer")
    http.users[user.id] = user
    token = _presented(user, "password_reset")
    body = {"token": token, "new_password": STRONG_PASSWORD}
    assert http("POST", "/api/auth/reset-password", json=body).status_code == 200
    assert http("POST", "/api/auth/reset-password", json=body).status_code == 400


# -- SSO state ---------------------------------------------------------------------

@pytest.mark.parametrize("name,accepted", _only("oauth_state"))
def test_sso_state_check_accepts_only_oauth_state(name, accepted):
    user = _User()
    if accepted:
        got = sso._check_state(_presented(user, name))
        assert got["nonce"] == "N-synthetic" and got["ru"].endswith("/api/auth/callback/azure")
        return
    with pytest.raises(HTTPException) as ei:
        sso._check_state(_presented(user, name))
    assert ei.value.status_code == 400


# -- legacy module (app/services/auth.py; its routers are not mounted) ------------

@pytest.mark.parametrize("name,accepted", _only("legacy_access"))
def test_legacy_auth_module_decode_accepts_only_its_own_purpose(monkeypatch, name, accepted):
    from app.services import auth as legacy
    monkeypatch.setattr(legacy.settings, "SECRET_KEY", settings.SECRET_KEY)
    user = _User()
    if accepted:
        assert legacy.decode_token(_presented(user, name))["sub"] == user.id
        return
    with pytest.raises(HTTPException) as ei:
        legacy.decode_token(_presented(user, name))
    assert ei.value.status_code == 401


def test_legacy_auth_module_mints_only_its_own_purpose(monkeypatch):
    from app.services import auth as legacy
    monkeypatch.setattr(legacy.settings, "SECRET_KEY", settings.SECRET_KEY)
    token = legacy.create_token({"sub": "u-legacy", "role": "viewer", "type": "access"})
    assert legacy.decode_token(token)["type"] == "legacy_access"
    with pytest.raises(HTTPException) as ei:
        security.decode_token(token)
    assert ei.value.status_code == 401


# ═══ 4. The application's own mint functions against every consumer ══════════════

def _minted(user):
    """purpose label -> token from the function the application really uses."""
    pair = security.create_token_pair(user.id, user.role, user.email)
    return {
        "access": pair["access_token"],
        "refresh": pair["refresh_token"],
        "password_reset": reset_api._create_reset_token(user.id, user.email, user.password_hash),
        "invitation": reset_api._create_reset_token(
            user.id, user.email, user.password_hash, reset_api.INVITE_TOKEN_EXPIRE),
        "email_verification": auth_api._create_verification_token(
            user.id, user.email, user.password_hash),
        "oauth_state": sso._make_state("https://api.example.test/api/auth/callback/azure", "N-m"),
        "self_test": tp.mint({"sub": user.id, "role": user.role, "exp": _now() + 60},
                             settings.SECRET_KEY, tp.SELF_TEST),
        "legacy_access": _legacy_minted(user),
    }


def _legacy_minted(user):
    from app.services import auth as legacy
    saved = legacy.settings.SECRET_KEY
    legacy.settings.SECRET_KEY = settings.SECRET_KEY
    try:
        return legacy.create_token({"sub": user.id, "role": user.role})
    finally:
        legacy.settings.SECRET_KEY = saved


MINTED = sorted(ISSUED)


def test_every_issued_purpose_has_a_mint_function_under_test():
    assert sorted(_minted(_User())) == MINTED == sorted(ISSUED)


@pytest.mark.parametrize("label", MINTED)
def test_minted_token_carries_exactly_one_purpose_claim(label):
    claims = _claims_of(_minted(_User())[label])
    expected_claim = "typ" if label == "oauth_state" else "type"
    other = "type" if expected_claim == "typ" else "typ"
    expected_value = "password_reset" if label == "invitation" else label
    assert claims[expected_claim] == expected_value and other not in claims
    assert isinstance(claims["exp"], int) and claims["exp"] > _now()


@pytest.mark.parametrize("purpose", sorted(PROFILE_ACCEPTS))
@pytest.mark.parametrize("label", MINTED)
def test_minted_token_is_accepted_by_its_own_profile_only(purpose, label):
    token = _minted(_User())[label]
    if label in PROFILE_ACCEPTS[purpose]:
        assert tp.decode_for_purpose(token, settings.SECRET_KEY, purpose)
    else:
        with pytest.raises(tp.TokenPurposeError):
            tp.decode_for_purpose(token, settings.SECRET_KEY, purpose)


@pytest.mark.parametrize("path", [VIEWER_ROUTE, ADMIN_ROUTE, ME_ROUTE])
@pytest.mark.parametrize("label", MINTED)
def test_http_minted_token_at_a_bearer_route(http, path, label):
    admin = _User("admin")
    http.users[admin.id] = admin
    r = http("GET", path, _minted(admin)[label])
    if label == "access":
        assert r.status_code not in (401, 403), (path, r.status_code, r.text[:200])
    else:
        assert r.status_code == 401, (path, label, r.status_code, r.text[:200])


@pytest.mark.parametrize("label", MINTED)
def test_http_minted_token_at_each_single_purpose_endpoint(http, label):
    token_user = _User("reviewer")
    http.users[token_user.id] = token_user

    r = http("POST", "/api/auth/refresh", json={"refresh_token": _minted(token_user)[label]})
    assert r.status_code == (200 if label == "refresh" else 400), (label, r.text[:200])

    pending = _unverified_user()
    http.users[pending.id] = pending
    r = http("POST", "/api/auth/verify-email", json={"token": _minted(pending)[label]})
    assert r.status_code == (200 if label == "email_verification" else 400), (label, r.text[:200])
    assert pending.is_verified is (label == "email_verification")

    target = _User("reviewer")
    before = target.password_hash
    http.users[target.id] = target
    r = http("POST", "/api/auth/reset-password",
             json={"token": _minted(target)[label], "new_password": STRONG_PASSWORD})
    ok = label in ("password_reset", "invitation")
    assert r.status_code == (200 if ok else 400), (label, r.text[:200])
    assert (target.password_hash != before) is ok

    if label == "oauth_state":
        assert sso._check_state(_minted(token_user)[label])["nonce"] == "N-m"
    else:
        with pytest.raises(HTTPException) as ei:
            sso._check_state(_minted(token_user)[label])
        assert ei.value.status_code == 400


def test_there_is_no_mint_function_without_a_purpose():
    assert not hasattr(security, "create_token")


def test_platform_self_test_round_trip_passes_and_its_token_is_not_a_bearer_token(http):
    result = _self_test_result()
    assert result == {"name": "auth", "passed": True, "detail": "JWT round-trip OK"}
    token = tp.mint({"sub": "qa-selftest", "role": "viewer", "exp": _now() + 60},
                    settings.SECRET_KEY, tp.SELF_TEST)
    assert http("GET", ME_ROUTE, token).status_code == 401


def _self_test_result():
    from app.Tefca import qa_engine
    for obj in vars(qa_engine).values():
        if isinstance(obj, type) and hasattr(obj, "check_auth"):
            return obj.check_auth(object.__new__(obj))
    raise AssertionError("no class with check_auth in app.Tefca.qa_engine")


# ═══ 5. Sign-in workflow, audit records and rejection logging ════════════════════

def _login_user(http, role="reviewer"):
    user = _User(role)
    user.password_hash = security.hash_password(STRONG_PASSWORD)
    http.users[user.id] = user
    http.users[user.email] = user        # the login lookup is by email
    return user


def test_password_sign_in_then_refresh_workflow_and_its_audit_records(http):
    user = _login_user(http)
    r = http("POST", "/api/auth/login", json={"email": user.email, "password": STRONG_PASSWORD})
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    access, refresh = body["access_token"], body["refresh_token"]

    # the audit record of the sign-in: written, classified, and free of token material
    rows = [row for row in http.added if getattr(row, "action", None) == "login_success"]
    assert len(rows) == 1
    row = rows[0]
    assert row.user_id == user.id and row.resource_type == "auth" and row.outcome == "success"
    assert row.details["email"] == user.email and row.correlation_id
    recorded = json.dumps(row.details, default=str)
    for secret in (access, refresh, access.split(".")[2], refresh.split(".")[2], STRONG_PASSWORD):
        assert secret not in recorded

    # the access token is a bearer credential; the refresh token is not
    me = http("GET", ME_ROUTE, access)
    assert me.status_code == 200 and me.json()["email"] == user.email
    assert http("GET", ME_ROUTE, refresh).status_code == 401
    assert http("GET", VIEWER_ROUTE, refresh).status_code == 401

    # the refresh token renews the session; the access token does not
    assert http("POST", "/api/auth/refresh", json={"refresh_token": access}).status_code == 400
    renewed = http("POST", "/api/auth/refresh", json={"refresh_token": refresh})
    assert renewed.status_code == 200, renewed.text[:200]
    assert http("GET", ME_ROUTE, renewed.json()["access_token"]).status_code == 200
    assert http("GET", ME_ROUTE, renewed.json()["refresh_token"]).status_code == 401


def test_failed_sign_in_audit_record_is_unchanged(http):
    user = _login_user(http)
    r = http("POST", "/api/auth/login", json={"email": user.email, "password": "wrong-" + STRONG_PASSWORD})
    assert r.status_code == 401
    rows = [row for row in http.added if getattr(row, "action", None) == "login_failed"]
    assert len(rows) == 1 and rows[0].outcome == "failure"
    assert rows[0].details["reason"] == "invalid_credentials"


def test_logout_audit_record_and_revocation_with_an_access_token(http):
    user = _login_user(http)
    tokens = http("POST", "/api/auth/login",
                  json={"email": user.email, "password": STRONG_PASSWORD}).json()
    assert http("POST", "/api/auth/logout", tokens["refresh_token"]).status_code == 401
    assert user.tokens_revoked_at is None
    assert http("POST", "/api/auth/logout", tokens["access_token"]).status_code == 200
    assert user.tokens_revoked_at is not None
    assert [row.action for row in http.added if getattr(row, "action", None) == "logout"] == ["logout"]


def test_sso_issued_application_tokens_follow_the_same_profiles(http):
    """The SSO callback issues the application pair through create_token_pair
    (app/api/azure_auth_routes.py); what it hands the browser is an access token."""
    user = _User("viewer")
    http.users[user.id] = user
    pair = security.create_token_pair(str(user.id), user.role, user.email)
    assert http("GET", ME_ROUTE, pair["access_token"]).status_code == 200
    assert http("GET", ME_ROUTE, pair["refresh_token"]).status_code == 401
    state = sso._make_state("https://api.example.test/api/auth/callback/azure", "N-sso")
    assert sso._check_state(state)["nonce"] == "N-sso"
    assert http("GET", ME_ROUTE, state).status_code == 401
    source = pathlib.Path(sso.__file__).read_text(encoding="utf-8")
    assert "tokens = create_token_pair(str(user.id), user.role, user.email)" in source
    assert '"access_token": tokens["access_token"]' in source
    assert "refresh_token" not in source


@pytest.fixture
def iam_log(caplog):
    """Everything the process logs at any level, from every logger."""
    caplog.set_level(logging.DEBUG)
    return caplog


_REJECTION = re.compile(r"token rejected: purpose mismatch expected=(?P<expected>[a-z_]+) "
                        r"presented=(?P<presented>[a-z_]+) correlation_id=(?P<cid>[A-Za-z0-9._:-]*)")


def _rejections(caplog):
    out = []
    for rec in caplog.records:
        if rec.name == "docuaction.iam":
            match = _REJECTION.fullmatch(rec.getMessage())
            assert match, rec.getMessage()
            out.append((match["expected"], match["presented"]))
    return out


def _leaks(text, user, token):
    head, body, sig = token.split(".")
    return [frag for frag in (token, body, sig, user.id, user.email) if frag in text]


@pytest.mark.parametrize("name", [n for n in PRESENTED if n != "access"])
async def test_bearer_rejection_is_logged_without_token_contents(iam_log, name):
    user = _User("admin")
    token = _presented(user, name)
    with pytest.raises(HTTPException):
        await security.get_current_user(creds=_creds(token), db=_Session({user.id: user}))
    lines = [rec.getMessage() for rec in iam_log.records if rec.name == "docuaction.iam"]
    assert len(lines) == 1, lines
    match = _REJECTION.fullmatch(lines[0])
    assert match, lines[0]
    assert match["expected"] == "access" and match["presented"] in tp.PRESENTED_CATEGORIES
    assert match["presented"] != "access"
    assert _leaks(" ".join(lines), user, token) == []


def test_http_rejection_logs_one_line_per_request_without_token_contents(http, iam_log):
    user = _User("admin")
    http.users[user.id] = user
    token = _presented(user, "refresh")
    assert http("GET", ME_ROUTE, token).status_code == 401
    assert _rejections(iam_log) == [("access", "refresh")]
    everything = " ".join(rec.getMessage() for rec in iam_log.records)
    assert _leaks(everything, user, token) == []


def test_refresh_rejection_is_logged_without_token_contents(http, iam_log):
    user = _User("reviewer")
    http.users[user.id] = user
    token = _presented(user, "access")
    assert http("POST", "/api/auth/refresh", json={"refresh_token": token}).status_code == 400
    assert _rejections(iam_log) == [("refresh", "access")]
    assert _leaks(" ".join(rec.getMessage() for rec in iam_log.records), user, token) == []


def test_accepted_access_token_logs_no_rejection(http, iam_log):
    user = _User("admin")
    http.users[user.id] = user
    assert http("GET", ME_ROUTE, _presented(user, "access")).status_code == 200
    assert [rec for rec in iam_log.records if "token rejected" in rec.getMessage()] == []


# ═══ 6. Structure ════════════════════════════════════════════════════════════════

APP_DIR = pathlib.Path(security.__file__).resolve().parents[1]


def _calls(path, name):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            called = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
            if called == name:
                out.append(node.lineno)
    return out


def test_only_the_profile_module_verifies_application_tokens_directly():
    """decode_hs256 verifies a signature without a purpose. The profile module is
    the one place in app/ allowed to call it; everything else names a purpose."""
    callers = sorted(
        str(p.relative_to(APP_DIR)).replace("\\", "/")
        for p in APP_DIR.rglob("*.py") if _calls(p, "decode_hs256"))
    assert callers == ["core/token_purpose.py"], callers


def test_only_the_profile_module_signs_application_tokens_directly():
    """encode_hs256 signs whatever it is given. The profile module is the one
    place in app/ allowed to call it; everything else mints with a purpose."""
    callers = sorted(
        str(p.relative_to(APP_DIR)).replace("\\", "/")
        for p in APP_DIR.rglob("*.py") if _calls(p, "encode_hs256"))
    assert callers == ["core/token_purpose.py"], callers


def test_the_mint_sites_are_the_known_ones():
    """A new place that issues tokens changes this list, and with it the matrix."""
    sites = {
        str(p.relative_to(APP_DIR)).replace("\\", "/"): len(_calls(p, "mint"))
        for p in APP_DIR.rglob("*.py") if _calls(p, "mint")}
    assert sites == {"Tefca/qa_engine.py": 1, "api/azure_auth_routes.py": 1,
                     "api/password_reset.py": 1, "api/routes.py": 1,
                     "core/security.py": 2, "services/auth.py": 1}, sites


def test_the_verify_sites_are_the_known_ones():
    sites = {
        str(p.relative_to(APP_DIR)).replace("\\", "/"): len(_calls(p, "decode_for_purpose"))
        for p in APP_DIR.rglob("*.py") if _calls(p, "decode_for_purpose")}
    assert sites == {"Tefca/qa_engine.py": 1, "api/azure_auth_routes.py": 1,
                     "api/password_reset.py": 1, "api/routes.py": 1,
                     "core/rate_limiter.py": 1, "core/security.py": 2,
                     "core/tenant.py": 1, "services/auth.py": 1}, sites

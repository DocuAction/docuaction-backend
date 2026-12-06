"""Negative/positive tests for Entra ID-token validation (no network).

Tokens are signed with locally generated RSA keys; the JWKS download and the
Microsoft token endpoint are replaced by in-process fakes.
"""
import base64
import json
import re
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
import jwt  # PyJWT: raw minting of test tokens, deliberately not via the app codec
from jwt.algorithms import RSAAlgorithm

from app.api import azure_auth_routes as sso
from app.core.database import get_db

TENANT = "11111111-1111-1111-1111-111111111111"
CLIENT = "22222222-2222-2222-2222-222222222222"
KID = "test-kid-1"


def _keypair():
    """Return (private PEM, public JWK dict) for a fresh RSA key."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    pub = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    pub["kid"] = KID
    return pem, pub


GOOD_PEM, GOOD_JWK = _keypair()
OTHER_PEM, _ = _keypair()


def _b64(data) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def _claims(**over):
    """Valid claim set; pass name=None to drop a claim."""
    now = int(time.time())
    c = {"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": CLIENT,
         "tid": TENANT, "sub": "abc", "exp": now + 600, "nbf": now - 5, "iat": now - 5,
         "nonce": "N1", "preferred_username": "User@Example.com", "name": "U"}
    c.update(over)
    return {k: v for k, v in c.items() if v is not None}


def _token(claims=None, pem=GOOD_PEM, kid=KID, alg="RS256"):
    return jwt.encode(claims or _claims(), pem, algorithm=alg, headers={"kid": kid})


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(sso, "CLIENT_ID", CLIENT)
    monkeypatch.setattr(sso, "CLIENT_SECRET", "s")
    monkeypatch.setattr(sso, "TENANT_ID", TENANT)
    monkeypatch.setattr(sso, "AUTHORITY", f"https://login.microsoftonline.com/{TENANT}")
    sso._jwks_cache.update({"keys": {}, "fetched_at": 0.0, "last_attempt_at": 0.0, "last_attempt_ok": True})
    calls = {"n": 0}

    async def fake_jwks():
        calls["n"] += 1
        return [GOOD_JWK]
    monkeypatch.setattr(sso, "_fetch_jwks", fake_jwks)
    return calls


async def _rejects(token, nonce="N1", reason=None):
    with pytest.raises(sso.IdTokenError) as ei:
        await sso.validate_id_token(token, nonce)
    if reason:
        assert ei.value.reason == reason
    return ei.value


async def test_valid_token_accepted():
    claims = await sso.validate_id_token(_token(), "N1")
    assert claims["tid"] == TENANT and claims["nonce"] == "N1"


async def test_alg_none_rejected():
    tok = f"{_b64({'alg': 'none', 'kid': KID, 'typ': 'JWT'})}.{_b64(_claims())}."
    await _rejects(tok, reason="bad_alg")


async def test_malformed_token_rejected():
    """Not a JWT at all (no valid header to parse) -> the 'malformed' path,
    distinct from 'bad_alg' (parseable header, wrong alg) and 'no_kid'
    (parseable header, missing kid) below."""
    await _rejects("not-a-jwt-at-all", reason="malformed")
    await _rejects("", reason="malformed")


async def test_header_missing_kid_rejected():
    tok = f"{_b64({'alg': 'RS256', 'typ': 'JWT'})}.{_b64(_claims())}.sig"
    await _rejects(tok, reason="no_kid")


async def test_hs256_algorithm_confusion_rejected():
    tok = jwt.encode(_claims(), "secret", algorithm="HS256", headers={"kid": KID})
    await _rejects(tok, reason="bad_alg")


async def test_wrong_signature_key_rejected():
    await _rejects(_token(pem=OTHER_PEM))


async def test_expired_rejected():
    await _rejects(_token(_claims(exp=int(time.time()) - 3600)))


async def test_not_yet_valid_rejected():
    await _rejects(_token(_claims(nbf=int(time.time()) + 3600)))


async def test_clock_leeway_boundary_accepted_outside_rejected():
    """CLOCK_LEEWAY_SECONDS=120 must actually be wired into the decode call, not
    just documented. A token 60s past exp (inside the leeway) should still be
    accepted; one 180s past exp (outside it) must still be rejected."""
    claims = await sso.validate_id_token(_token(_claims(exp=int(time.time()) - 60)), "N1")
    assert claims["tid"] == TENANT
    await _rejects(_token(_claims(exp=int(time.time()) - 180)))


async def test_wrong_audience_rejected():
    await _rejects(_token(_claims(aud="someone-else")))


async def test_wrong_issuer_rejected():
    await _rejects(_token(_claims(iss="https://login.microsoftonline.com/other/v2.0")))


async def test_wrong_tid_rejected():
    await _rejects(_token(_claims(tid="99999999-9999-9999-9999-999999999999")),
                   reason="tid_mismatch")


@pytest.mark.parametrize("missing", ["exp", "iss", "aud", "sub", "tid"])
async def test_missing_claims_rejected(missing):
    await _rejects(_token(_claims(**{missing: None})))


async def test_tampered_payload_rejected():
    h, p, sg = _token().split(".")
    body = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
    body["preferred_username"] = "admin@example.com"
    await _rejects(f"{h}.{_b64(body)}.{sg}")


async def test_nonce_mismatch_and_missing_rejected():
    await _rejects(_token(), nonce="OTHER", reason="nonce_mismatch")
    await _rejects(_token(_claims(nonce=None)), reason="nonce_mismatch")


async def test_no_expected_nonce_skips_the_check():
    """expected_nonce=None means the caller isn't doing nonce-bound login (e.g.
    a non-interactive flow) -- the nonce check must be skipped entirely, not
    compared against the string 'None'."""
    claims = await sso.validate_id_token(_token(), None)
    assert claims["nonce"] == "N1"
    claims = await sso.validate_id_token(_token(_claims(nonce=None)), None)
    assert "nonce" not in claims


async def test_unknown_kid_rejected_after_single_refetch(_cfg):
    await _rejects(_token(kid="rotated-away"), reason="unknown_kid")
    assert _cfg["n"] == 1


async def test_key_rotation_refetches_then_accepts(monkeypatch, _cfg):
    await sso.validate_id_token(_token(), "N1")           # populate cache
    new_pem, new_jwk = _keypair()
    new_jwk["kid"] = "kid-2"

    async def rotated():
        _cfg["n"] += 1
        return [GOOD_JWK, new_jwk]
    monkeypatch.setattr(sso, "_fetch_jwks", rotated)
    sso._jwks_cache["fetched_at"] -= sso.JWKS_REFRESH_COOLDOWN + 1
    ok = await sso.validate_id_token(_token(pem=new_pem, kid="kid-2"), "N1")
    assert ok["tid"] == TENANT
    assert _cfg["n"] == 2


async def test_jwks_cached_across_validations(_cfg):
    await sso.validate_id_token(_token(), "N1")
    await sso.validate_id_token(_token(), "N1")
    assert _cfg["n"] == 1


async def test_jwks_unavailable_is_502(monkeypatch):
    async def boom():
        raise sso.IdTokenError("jwks_unavailable", 502)
    monkeypatch.setattr(sso, "_fetch_jwks", boom)
    err = await _rejects(_token(), reason="jwks_unavailable")
    assert err.status == 502


# ---- JWKS cache policy: failure cooldown, repeated requests, recovery (2026-10-19) ----

async def test_repeated_requests_during_an_outage_do_not_each_retry(monkeypatch):
    """Security-reviewed cache policy: a failed fetch must be rate limited the
    same way a successful one is. Before this, `fetched_at` only advanced on
    success, so every request carrying an unrecognized kid during an outage
    made its own fresh outbound attempt -- a login storm during a real JWKS
    outage would have hammered Microsoft's discovery endpoint once per
    incoming login, unthrottled."""
    calls = {"n": 0}

    async def boom():
        calls["n"] += 1
        raise sso.IdTokenError("jwks_unavailable", 502)
    monkeypatch.setattr(sso, "_fetch_jwks", boom)

    await _rejects(_token(), reason="jwks_unavailable")
    await _rejects(_token(), reason="jwks_unavailable")
    await _rejects(_token(), reason="jwks_unavailable")
    assert calls["n"] == 1, "a second and third request inside the failure cooldown must not retry"


async def test_recovery_after_the_failure_cooldown_expires(monkeypatch, _cfg):
    """A later attempt, once the cooldown has elapsed, can still succeed and
    the cache genuinely recovers -- the failure path is a rate limit, not a
    permanent circuit-breaker trip."""
    async def boom():
        raise sso.IdTokenError("jwks_unavailable", 502)
    monkeypatch.setattr(sso, "_fetch_jwks", boom)
    await _rejects(_token(), reason="jwks_unavailable")

    monkeypatch.setattr(sso, "_fetch_jwks", _cfg_fake_jwks_for(_cfg))
    sso._jwks_cache["last_attempt_at"] -= sso.JWKS_FAILURE_COOLDOWN_SECONDS + 1
    claims = await sso.validate_id_token(_token(), "N1")
    assert claims["tid"] == TENANT
    assert sso._jwks_cache["last_attempt_ok"] is True


def _cfg_fake_jwks_for(calls):
    async def fake_jwks():
        calls["n"] += 1
        return [GOOD_JWK]
    return fake_jwks


async def test_an_unrelated_kid_during_the_failure_cooldown_is_still_jwks_unavailable_not_unknown_kid(monkeypatch):
    """While in the failure cooldown, the caller must not get a misleading
    'unknown_kid' (which would read as "your token is wrong") for what is
    actually "we could not check" -- the distinction matters because only
    one of the two is the caller's fault."""
    async def boom():
        raise sso.IdTokenError("jwks_unavailable", 502)
    monkeypatch.setattr(sso, "_fetch_jwks", boom)
    await _rejects(_token(), reason="jwks_unavailable")
    err = await _rejects(_token(kid="some-other-kid"))
    assert err.reason == "jwks_unavailable", "must not surface as unknown_kid while the cause is an outage"


async def test_a_failed_refetch_falls_back_to_the_already_cached_key_not_jwks_unavailable(monkeypatch, _cfg):
    """CodeRabbit (PR #150, Advanced-Tier security pass): a key already
    verified once against Microsoft does not stop being cryptographically
    valid just because a later refresh attempt happens to fail -- a short
    outage must not turn an already-trusted key into a 502 for every sign-in
    using it. Bounded, not indefinite: this only engages while refetch
    attempts are actively failing; the next successful fetch replaces the
    whole key set."""
    await sso.validate_id_token(_token(), "N1")  # populate the cache for KID
    assert KID in sso._jwks_cache["keys"]

    async def boom():
        raise sso.IdTokenError("jwks_unavailable", 502)
    monkeypatch.setattr(sso, "_fetch_jwks", boom)
    sso._jwks_cache["fetched_at"] -= sso.JWKS_TTL_SECONDS + 1  # past the TTL -> forces a real refetch attempt

    claims = await sso.validate_id_token(_token(), "N1")  # same kid as before
    assert claims["tid"] == TENANT
    assert sso._jwks_cache["last_attempt_ok"] is False  # the refetch genuinely failed


async def test_an_unknown_kid_with_no_prior_success_still_fails_closed_during_an_outage(monkeypatch):
    """The stale-key fallback above must never extend to a kid that was never
    actually fetched and verified -- that would be "accept an unverifiable
    token", exactly what it must not do."""
    async def boom():
        raise sso.IdTokenError("jwks_unavailable", 502)
    monkeypatch.setattr(sso, "_fetch_jwks", boom)
    err = await _rejects(_token(kid="never-seen-before"), reason="jwks_unavailable")
    assert err.status == 502


async def test_concurrent_cold_start_requests_fetch_jwks_only_once(_cfg):
    """Concurrent refresh: asyncio is cooperative, not parallel, but
    _fetch_jwks awaits network I/O and yields control -- without the lock,
    two simultaneous logins on a cold cache would each independently decide
    a refetch is needed and both call out to Microsoft."""
    import asyncio as _asyncio

    results = await _asyncio.gather(
        sso.validate_id_token(_token(), "N1"),
        sso.validate_id_token(_token(), "N1"),
    )
    assert all(r["tid"] == TENANT for r in results)
    assert _cfg["n"] == 1, "two concurrent cold-start validations must share one JWKS fetch"


# ---- callback integration: the only browser-supplied inputs are code/state ----

class _FakeResult:
    def __init__(self, user):
        self._u = user

    def scalar_one_or_none(self):
        return self._u


class _FakeDB:
    def __init__(self, user=None):
        self.user, self.added = user, []

    async def execute(self, *_a, **_k):
        return _FakeResult(self.user)

    def add(self, o):
        self.added.append(o)

    async def commit(self):
        pass

    async def refresh(self, o):
        o.id = getattr(o, "id", None) or 1


def _client(monkeypatch, id_token, mode):
    # `mode` is what a deployment might still have configured. It must make no
    # difference: the attribute is forced here to prove that it grants nothing.
    monkeypatch.setattr(sso, "ID_TOKEN_VALIDATION", mode)

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, data=None):
            return SimpleNamespace(status_code=200, text="",
                                   json=lambda: {"id_token": id_token})
    monkeypatch.setattr(sso.httpx, "AsyncClient", FakeClient)
    db = _FakeDB()
    app = FastAPI()
    app.include_router(sso.router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app, follow_redirects=False), db


def _state(nonce="N1"):
    return sso._make_state("https://x/api/auth/callback/azure", nonce)


def _cb(c, **params):
    return c.get("/api/auth/callback/azure", params=params)


def test_callback_valid_login_identical_whatever_the_old_setting_says(monkeypatch):
    for mode in ("audit", "enforce"):
        c, db = _client(monkeypatch, _token(), mode)
        r = _cb(c, code="c", state=_state())
        assert r.status_code == 302, mode
        assert "access_token=" in r.headers["location"]
        assert db.added and db.added[0].email == "user@example.com"


def test_callback_enforce_rejects_token_signed_by_wrong_key(monkeypatch):
    c, db = _client(monkeypatch, _token(pem=OTHER_PEM), "enforce")
    r = _cb(c, code="c", state=_state())
    assert r.status_code == 403 and not db.added


def test_callback_enforce_rejects_missing_aud_and_tid(monkeypatch):
    # The legacy checks were fail-open when aud/tid were absent.
    for tok in (_token(_claims(aud=None)), _token(_claims(tid=None))):
        c, db = _client(monkeypatch, tok, "enforce")
        r = _cb(c, code="c", state=_state())
        assert r.status_code == 403 and not db.added


def test_callback_enforce_rejects_nonce_from_other_flow(monkeypatch):
    c, db = _client(monkeypatch, _token(), "enforce")
    r = _cb(c, code="c", state=_state("DIFFERENT"))
    assert r.status_code == 403 and not db.added


def test_callback_old_audit_setting_no_longer_admits_a_wrongly_signed_token(monkeypatch):
    c, db = _client(monkeypatch, _token(pem=OTHER_PEM), "audit")
    r = _cb(c, code="c", state=_state())
    assert r.status_code == 403 and not db.added
    assert "access_token" not in r.text and "location" not in r.headers


def test_callback_has_no_browser_supplied_token_path(monkeypatch):
    """An id_token query parameter is ignored: the only token read is the one
    returned by the server-side code exchange."""
    c, db = _client(monkeypatch, _token(pem=OTHER_PEM), "enforce")
    browser_token = _token()          # valid, but supplied by the browser
    r = _cb(c, code="c", state=_state(), id_token=browser_token)
    assert r.status_code == 403 and not db.added
    assert _cb(c, id_token=browser_token).status_code == 400
    assert _cb(c, code="c", state="forged").status_code == 400


def test_login_sends_nonce_matching_state(monkeypatch):
    c, _ = _client(monkeypatch, _token(), "audit")
    r = c.get("/api/auth/login/azure")
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["nonce"][0] == sso._check_state(q["state"][0])["nonce"]


# --- AZURE_AD_ID_TOKEN_VALIDATION mode resolution (CWE-1188 guard) ---------------

@pytest.mark.parametrize("raw", [None, "", "   ", "enforce", " Enforce ", "ENFORCE"])
def test_setting_unset_or_enforce_is_silent_and_enforces(raw, caplog):
    with caplog.at_level("WARNING", logger="docuaction.azure_auth"):
        assert sso.resolve_id_token_validation_mode(raw) == "enforce"
    assert not caplog.records


@pytest.mark.parametrize("raw", ["audit", "AUDIT", " Audit "])
def test_setting_audit_still_enforces_and_says_it_is_ignored(raw, caplog):
    with caplog.at_level("WARNING", logger="docuaction.azure_auth"):
        assert sso.resolve_id_token_validation_mode(raw) == "enforce"
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "IGNORED" in msg and "always enforced" in msg


@pytest.mark.parametrize("raw", ["enforced", "enforce!", "true", "1", "off", "enfroce"])
def test_setting_unrecognised_value_still_enforces_with_redacted_warning(raw, caplog):
    with caplog.at_level("WARNING", logger="docuaction.azure_auth"):
        assert sso.resolve_id_token_validation_mode(raw) == "enforce"
    assert len(caplog.records) == 1
    record = caplog.records[0]
    msg = record.getMessage()
    assert "UNRECOGNISED" in msg and "IGNORED" in msg and "always enforced" in msg
    # a fixed sentence: no arguments, so nothing derived from the value is logged
    assert record.args in ((), None)
    assert msg == ("AZURE_AD_ID_TOKEN_VALIDATION has an UNRECOGNISED value; it is IGNORED. "
                   "ID-token validation is always enforced. Remove the setting.")


def test_setting_warning_never_echoes_a_token_shaped_value(caplog):
    secret = "eyJhbGciOiJSUzI1NiJ9.SECRETPAYLOAD.SIG"
    with caplog.at_level("WARNING", logger="docuaction.azure_auth"):
        assert sso.resolve_id_token_validation_mode(secret) == "enforce"
    assert "SECRETPAYLOAD" not in caplog.text and "eyJ" not in caplog.text


def test_bad_signature_is_rejected_and_logged_without_token_text(monkeypatch, caplog):
    """The log line that used to mean "would have been rejected" now records a
    rejection: 403, no user, reason code only."""
    c, db = _client(monkeypatch, _token(pem=OTHER_PEM), "audit")
    with caplog.at_level("WARNING", logger="docuaction.azure_auth"):
        r = _cb(c, code="c", state=_state())
    assert r.status_code == 403 and not db.added
    assert any("Azure ID token validation failed: reason=" in m and "mode=enforce" in m
               for m in caplog.messages)
    assert not any("mode=audit" in m for m in caplog.messages)
    assert "eyJ" not in caplog.text


def test_every_rejection_reason_has_a_fixed_log_line_and_no_other_can_be_logged(monkeypatch, caplog):
    """The line is looked up whole; a reason that is not on the list, however it
    got there, is logged as 'unlisted' and its text never reaches the log."""
    import inspect

    src = inspect.getsource(sso)
    raised = set(re.findall(r'IdTokenError\("([a-z_]+)"', src)) - {"invalid_"}     # prefix of the three below
    assert raised <= set(sso.ID_TOKEN_REJECTION_REASONS)
    from app.core import jwt_codec
    for cls in (jwt_codec.JWTError, jwt_codec.ExpiredSignatureError, jwt_codec.JWTClaimsError):
        assert "invalid_" + cls.__name__.lower() in sso.ID_TOKEN_REJECTION_REASONS
    for reason in sso.ID_TOKEN_REJECTION_REASONS:
        assert sso._REJECTION_LOG_LINES[reason] == f"Azure ID token validation failed: reason={reason} mode=enforce"

    async def boom(id_token, nonce):
        raise sso.IdTokenError("eyJhbGciOi-SECRET-CLAIM user@example.com")
    c, db = _client(monkeypatch, _token(), "audit")
    monkeypatch.setattr(sso, "validate_id_token", boom)
    with caplog.at_level("WARNING", logger="docuaction.azure_auth"):
        assert _cb(c, code="c", state=_state()).status_code == 403
    lines = [r for r in caplog.records if "validation failed" in r.getMessage()]
    assert [r.getMessage() for r in lines] == ["Azure ID token validation failed: reason=unlisted mode=enforce"]
    assert all(r.args in ((), None) for r in lines)
    assert "SECRET" not in caplog.text and "eyJ" not in caplog.text and not db.added


@pytest.mark.parametrize("case,reason", [
    ("wrong_key", "invalid_jwterror"), ("expired", "invalid_expiredsignatureerror"),
    ("other_audience", "invalid_jwtclaimserror"), ("alg_none", "bad_alg"), ("no_kid", "no_kid"),
    ("unknown_kid", "unknown_kid"), ("malformed", "malformed"), ("nonce_mismatch", "nonce_mismatch"),
])
def test_rejection_log_line_keeps_its_signature(monkeypatch, caplog, case, reason):
    c, _ = _client(monkeypatch, _bad_tokens()[case], "audit")
    with caplog.at_level("WARNING", logger="docuaction.azure_auth"):
        assert _cb(c, code="c", state=_state()).status_code == 403
    assert f"Azure ID token validation failed: reason={reason} mode=enforce" in caplog.messages


# --- No sign-in on unverified claims, whatever is configured (2026-12-06) ---------

def _bad_tokens():
    """name -> a token that must never sign anyone in."""
    return {
        "wrong_key": _token(pem=OTHER_PEM),
        "alg_none": f"{_b64({'alg': 'none', 'kid': KID, 'typ': 'JWT'})}.{_b64(_claims())}.",
        "hs256": jwt.encode(_claims(), "s" * 40, algorithm="HS256", headers={"kid": KID}),
        "expired": _token(_claims(exp=int(time.time()) - 3600)),
        "missing_aud": _token(_claims(aud=None)),
        "missing_tid": _token(_claims(tid=None)),
        "other_tenant": _token(_claims(tid="33333333-3333-3333-3333-333333333333")),
        "other_audience": _token(_claims(aud="someone-else")),
        "nonce_mismatch": _token(_claims(nonce="OTHER")),
        "malformed": "not-a-jwt-at-all",
        "unknown_kid": _token(kid="no-such-kid"),
        "no_kid": f"{_b64({'alg': 'RS256', 'typ': 'JWT'})}.{_b64(_claims())}.sig",
        "kid_not_a_string": f"{_b64({'alg': 'RS256', 'kid': 7, 'typ': 'JWT'})}.{_b64(_claims())}.sig",
        "kid_is_a_list": f"{_b64({'alg': 'RS256', 'kid': [KID], 'typ': 'JWT'})}.{_b64(_claims())}.sig",
        "unsigned_admin_claims": f"{_b64({'alg': 'RS256', 'kid': KID})}."
                                 f"{_b64(_claims(roles=['admin'], preferred_username='admin@example.com'))}.",
    }


@pytest.mark.parametrize("configured", [None, "", "audit", "AUDIT", "enforce", "enforced", "off"])
@pytest.mark.parametrize("case", sorted(_bad_tokens()))
def test_no_configuration_lets_an_invalid_token_sign_in(monkeypatch, configured, case):
    monkeypatch.setenv("AZURE_AD_ID_TOKEN_VALIDATION", configured or "")
    resolved = sso.resolve_id_token_validation_mode(configured)
    assert resolved == "enforce"
    # Force the legacy attribute to the raw configured value as well: it must grant nothing.
    c, db = _client(monkeypatch, _bad_tokens()[case], configured or "audit")
    r = _cb(c, code="c", state=_state())
    assert r.status_code == 403, (case, configured, r.status_code)
    assert not db.added
    assert "access_token" not in r.text and "access_token" not in r.headers.get("location", "")


def test_jwks_unavailable_is_502_and_signs_nobody_in(monkeypatch):
    c, db = _client(monkeypatch, _token(), "audit")

    async def down():
        raise sso.IdTokenError("jwks_unavailable", 502)
    monkeypatch.setattr(sso, "_get_signing_key", lambda kid: down())
    r = _cb(c, code="c", state=_state())
    assert r.status_code == 502 and not db.added


def test_rejection_happens_before_any_database_access(monkeypatch):
    c, db = _client(monkeypatch, _token(pem=OTHER_PEM), "audit")
    touched = []

    async def execute(*a, **k):
        touched.append("execute")
        raise AssertionError("database read after a failed validation")
    monkeypatch.setattr(db, "execute", execute)
    assert _cb(c, code="c", state=_state()).status_code == 403
    assert touched == []


def test_callback_has_no_branch_on_the_setting_and_no_unverified_claim_read():
    """Structural: the callback cannot be configured into accepting a failed token."""
    import ast
    import inspect

    src = inspect.getsource(sso)
    tree = ast.parse(src)
    callback = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "callback_azure")
    names = {n.id for n in ast.walk(callback) if isinstance(n, ast.Name)}
    assert "ID_TOKEN_VALIDATION" not in names, "the callback must not read the legacy mode attribute"
    # every `claims` binding in the callback comes from validate_id_token
    for node in ast.walk(callback):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "claims" for t in node.targets):
            call = node.value.value if isinstance(node.value, ast.Await) else node.value
            assert isinstance(call, ast.Call) and getattr(call.func, "id", "") == "validate_id_token"
    assert "verify_signature" not in src and "unverified_claims" not in src
    # the except-branch for a failed validation always raises
    handler = next(h for n in ast.walk(callback) if isinstance(n, ast.Try) for h in n.handlers
                   if getattr(h.type, "id", "") == "IdTokenError")
    assert isinstance(handler.body[-1], ast.Raise)


def test_catalog_sql_header_and_column_privileges_query():
    import pathlib
    sql = (pathlib.Path(__file__).resolve().parents[1] / "docs" / "READ_ONLY_CATALOG_QUERIES_DEV.sql").read_text(encoding="utf-8")
    head = sql.split("-- 1.")[0]
    assert "query 10" in head and "reads application rows" in head
    assert "information_schema.column_privileges" in sql and "column_name" in sql

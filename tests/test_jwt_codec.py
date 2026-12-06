"""JWT library replacement (python-jose -> PyJWT, 2026-12-05): the security contract.

Everything here runs without a database. Tokens for negative cases are built BY
HAND (base64 + hmac) or with raw PyJWT, never through app.core.jwt_codec, so a
defect in the codec cannot hide itself by minting what it will later accept.

Sections
  1. Compatibility: tokens minted by python-jose 3.5.0 before the change still
     verify (fixed vectors), plus a live two-way check when jose is importable.
  2. HS256 application tokens: negative cases and the empty/short-key guard.
  3. The same failures at the application boundary: status codes unchanged.
  4. RBAC denial and cross-user/cross-tenant denial.
  5. RS256 (Entra ID token): algorithm confusion, key-type checks, reason codes.
  6. Structure: nothing else in app/ imports a JWT library; pins.
"""
import ast
import base64
import hashlib
import hmac
import json
import pathlib
import time
import uuid
from datetime import datetime

import jwt as pyjwt  # raw PyJWT, for minting only
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from app.api import azure_auth_routes as sso
from app.core import jwt_codec as codec
from app.core import security
from app.core.config import settings
from app.core.database import get_db
from app.core.jwt_codec import ExpiredSignatureError, JWTClaimsError, JWTError
from app.main import app

REPO = pathlib.Path(__file__).resolve().parents[1]

# A labelled test constant, not a secret. It is the key the compatibility vectors
# were minted with (raw/gen_jose_vectors.py in the evidence folder).
VECTOR_KEY = "compat-vector-test-key-NOT-A-SECRET-0123456789abcdef0123456789abcdef"
OTHER_KEY = "another-test-key-NOT-A-SECRET-" + "f" * 40

# name -> (claims, SHA-256 of the compact serialization python-jose 3.5.0 minted
# for those claims with VECTOR_KEY, HS256, on 2026-12-06).
#
# No minted serialization is stored in this file. Each one is rebuilt when the
# tests are collected, from the claims above it, with the standard library only
# (json + base64 + hmac; `_jose_vector`), and the rebuilt text must hash to the
# recorded digest. So the string every compatibility test uses is proven to be,
# byte for byte, what the old library produced, without a JWT library taking
# part in building it and without that string living in the repository.
JOSE_VECTOR_CLAIMS = {
    "access": (
        {"sub": "0f8fad5b-d9cb-469f-a165-70867728950e", "role": "reviewer", "exp": 4102444800, "iat": 1796428800, "type": "access", "jti": "11111111-1111-4111-8111-111111111111"},
        "580ada7a391322e6177f879c35adab800e6c597cbc1ef92a0d775809cf6b6c3d",
    ),
    "refresh": (
        {"sub": "0f8fad5b-d9cb-469f-a165-70867728950e", "role": "reviewer", "exp": 4102444800, "iat": 1796428800, "type": "refresh", "jti": "22222222-2222-4222-8222-222222222222"},
        "90b9e47602493b855b60a1f6799ca625ff9366b0200f3e1491ba99d3ead99672",
    ),
    "password_reset": (
        {"sub": "0f8fad5b-d9cb-469f-a165-70867728950e", "email": "user@example.com", "type": "password_reset", "jti": "33333333-3333-4333-8333-333333333333", "pwf": "abcdef0123456789", "exp": 4102444800},
        "8b417759d94ae95a9d6840deaa2f74e16c97e6aeb5b3f4e0951bee081b76c7b8",
    ),
    "email_verification": (
        {"sub": "0f8fad5b-d9cb-469f-a165-70867728950e", "email": "user@example.com", "type": "email_verification", "jti": "44444444-4444-4444-8444-444444444444", "vfp": "0123456789abcdef", "exp": 4102444800},
        "4b4c65d52d1a73e4cdd5581479f1290435707956c278a76709f5b2b528552351",
    ),
    "oauth_state": (
        {"typ": "oauth_state", "nonce": "N-compat", "ru": "https://api.example.test/api/auth/callback/azure", "exp": 4102444800},
        "8ae2657942a5460d1cf69eff19bb30952e484bd3c320e3d692bdcd91370fb938",
    ),
}
JOSE_EXPIRED_CLAIMS = (
    {"sub": "0f8fad5b-d9cb-469f-a165-70867728950e", "role": "reviewer", "exp": 1577836800, "iat": 1577833200, "type": "access", "jti": "55555555-5555-4555-8555-555555555555"},
    "500ff1066a36c388b22a68e377a7495b2e82977daa4957d75d7508d399105972",
)


def _jose_vector(claims, digest):
    """The compact serialization for `claims`, rebuilt with the standard library
    and checked against the digest of what python-jose minted."""
    def b64(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    def seg(obj):
        return b64(json.dumps(obj, separators=(",", ":")).encode())

    signing_input = f"{seg({'alg': 'HS256', 'typ': 'JWT'})}.{seg(claims)}"
    mac = hmac.new(VECTOR_KEY.encode(), signing_input.encode(), hashlib.sha256).digest()
    rebuilt = f"{signing_input}.{b64(mac)}"
    assert hashlib.sha256(rebuilt.encode()).hexdigest() == digest, "rebuilt vector differs from the python-jose original"
    return rebuilt


JOSE_VECTORS = {name: (claims, _jose_vector(claims, digest))
                for name, (claims, digest) in JOSE_VECTOR_CLAIMS.items()}
JOSE_EXPIRED_ACCESS = _jose_vector(*JOSE_EXPIRED_CLAIMS)


# -- hand-rolled minting ---------------------------------------------------------

def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _seg(obj) -> str:
    return _b64(json.dumps(obj, separators=(",", ":")).encode())


def _hs(claims, key, alg="HS256", digest=hashlib.sha256, header=None) -> str:
    """An HMAC-signed token built without any JWT library."""
    key = key.encode() if isinstance(key, str) else key
    head = _seg(header or {"alg": alg, "typ": "JWT"})
    body = _seg(claims)
    sig = hmac.new(key, f"{head}.{body}".encode(), digest).digest()
    return f"{head}.{body}.{_b64(sig)}"


def _now() -> int:
    return int(time.time())


def _access(**over):
    c = {"sub": str(uuid.uuid4()), "role": "viewer", "exp": _now() + 600,
         "iat": _now() - 1, "type": "access", "jti": str(uuid.uuid4())}
    c.update(over)
    return {k: v for k, v in c.items() if v is not ...}


@pytest.fixture
def vector_key(monkeypatch):
    """Point the application at the vector key for one test."""
    monkeypatch.setattr(settings, "SECRET_KEY", VECTOR_KEY)
    return VECTOR_KEY


# ═══ 1. Compatibility with tokens issued before the change ═══════════════════════

@pytest.mark.parametrize("name", sorted(JOSE_VECTORS))
def test_token_minted_by_python_jose_still_verifies(name):
    claims, token = JOSE_VECTORS[name]
    assert codec.decode_hs256(token, VECTOR_KEY) == claims


@pytest.mark.parametrize("name", sorted(JOSE_VECTORS))
def test_new_code_mints_byte_identical_tokens(name):
    """Same header, same claim order, same signature: an older revision of the
    application (rollback) accepts what this one issues, by construction."""
    claims, token = JOSE_VECTORS[name]
    assert codec.encode_hs256(claims, VECTOR_KEY) == token


def test_python_jose_minted_expired_token_is_still_expired():
    with pytest.raises(ExpiredSignatureError):
        codec.decode_hs256(JOSE_EXPIRED_ACCESS, VECTOR_KEY)


def test_python_jose_vector_does_not_verify_under_another_key():
    with pytest.raises(JWTError):
        codec.decode_hs256(JOSE_VECTORS["access"][1], OTHER_KEY)


def test_python_jose_access_vector_passes_the_application_decode(vector_key):
    claims, token = JOSE_VECTORS["access"]
    assert security.decode_token(token) == claims


def test_python_jose_state_vector_passes_the_sso_state_check(vector_key):
    claims, token = JOSE_VECTORS["oauth_state"]
    assert sso._check_state(token) == claims


async def test_python_jose_refresh_vector_passes_refresh_and_access_vector_does_not(vector_key):
    sub = JOSE_VECTORS["refresh"][0]["sub"]
    user = _User("reviewer", uid=sub)
    pair = await security.refresh_access_token(JOSE_VECTORS["refresh"][1], _Session({sub: user}))
    assert security.decode_token(pair["access_token"])["sub"] == sub
    with pytest.raises(HTTPException) as ei:
        await security.refresh_access_token(JOSE_VECTORS["access"][1], _Session({sub: user}))
    assert ei.value.status_code == 400


def test_live_cross_library_round_trip_both_directions():
    """Runs only where python-jose is still installed (it is not in
    requirements.txt any more). Forward: jose mints, new code verifies. Reverse:
    new code mints, jose verifies - the rollback direction."""
    jose_jwt = pytest.importorskip("jose.jwt")
    from datetime import timedelta
    claims = {"sub": str(uuid.uuid4()), "role": "admin", "type": "access",
              "jti": str(uuid.uuid4()), "iat": datetime.utcnow(),
              "exp": datetime.utcnow() + timedelta(minutes=15)}
    old = jose_jwt.encode(dict(claims), VECTOR_KEY, algorithm="HS256")
    got = codec.decode_hs256(old, VECTOR_KEY)
    assert got["sub"] == claims["sub"] and got["type"] == "access"
    new = codec.encode_hs256(dict(claims), VECTOR_KEY)
    assert jose_jwt.decode(new, VECTOR_KEY, algorithms=["HS256"]) == got


# ═══ 2. HS256 application tokens: negative cases ═════════════════════════════════

def test_valid_hand_built_token_is_accepted():
    claims = _access()
    assert codec.decode_hs256(_hs(claims, VECTOR_KEY), VECTOR_KEY) == claims


@pytest.mark.parametrize("alg", ["none", "None", "NONE", "nOnE"])
def test_alg_none_is_rejected(alg):
    head = _seg({"alg": alg, "typ": "JWT"})
    body = _seg(_access(role="admin"))
    for token in (f"{head}.{body}.", f"{head}.{body}",
                  f"{head}.{body}.{_b64(b'x' * 32)}"):
        with pytest.raises(JWTError):
            codec.decode_hs256(token, VECTOR_KEY)


@pytest.mark.parametrize("alg,digest", [("HS384", hashlib.sha384), ("HS512", hashlib.sha512)])
def test_other_hmac_algorithm_with_the_right_key_is_rejected(alg, digest):
    token = _hs(_access(), VECTOR_KEY, alg=alg, digest=digest)
    with pytest.raises(JWTError):
        codec.decode_hs256(token, VECTOR_KEY)


@pytest.mark.parametrize("alg", ["RS256", "ES256", "PS256", "EdDSA", "HS256 ", "hs256", ""])
def test_header_naming_another_algorithm_is_rejected(alg):
    """The header's alg never selects the verifier, even with a correct HS256 MAC."""
    token = _hs(_access(), VECTOR_KEY, header={"alg": alg, "typ": "JWT"})
    with pytest.raises(JWTError):
        codec.decode_hs256(token, VECTOR_KEY)


def test_header_without_alg_is_rejected():
    with pytest.raises(JWTError):
        codec.decode_hs256(_hs(_access(), VECTOR_KEY, header={"typ": "JWT"}), VECTOR_KEY)


def test_wrong_key_is_rejected():
    with pytest.raises(JWTError):
        codec.decode_hs256(_hs(_access(), OTHER_KEY), VECTOR_KEY)


def test_expired_is_rejected_with_no_leeway():
    with pytest.raises(ExpiredSignatureError):
        codec.decode_hs256(_hs(_access(exp=_now() - 2), VECTOR_KEY), VECTOR_KEY)


def test_missing_exp_is_rejected():
    with pytest.raises(JWTError) as ei:
        codec.decode_hs256(_hs(_access(exp=...), VECTOR_KEY), VECTOR_KEY)
    assert type(ei.value) is JWTError


def test_tampered_payload_is_rejected():
    head, body, sig = _hs(_access(role="viewer"), VECTOR_KEY).split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    claims["role"] = "admin"
    with pytest.raises(JWTError):
        codec.decode_hs256(f"{head}.{_seg(claims)}.{sig}", VECTOR_KEY)


def test_tampered_signature_and_header_are_rejected():
    head, body, sig = _hs(_access(), VECTOR_KEY).split(".")
    flipped = ("A" if sig[0] != "A" else "B") + sig[1:]
    with pytest.raises(JWTError):
        codec.decode_hs256(f"{head}.{body}.{flipped}", VECTOR_KEY)
    with pytest.raises(JWTError):
        codec.decode_hs256(f"{_seg({'alg': 'HS256', 'typ': 'JWT', 'kid': 'x'})}.{body}.{sig}",
                           VECTOR_KEY)


MALFORMED = ["", " ", "abc", "a.b", "a.b.c", "a.b.c.d", "..", "...", ".", None, 5, 1.5,
             b"\xff\xfe", [], {}, "eyJhbGciOiJIUzI1NiJ9", "eyJhbGciOiJIUzI1NiJ9..",
             "eyJhbGciOiJIUzI1NiJ9.e30", "x" * 10000, "é.é.é"]


@pytest.mark.parametrize("token", MALFORMED, ids=[repr(t)[:24] for t in MALFORMED])
def test_malformed_input_raises_jwterror_and_nothing_else(token):
    fns = [lambda t: codec.decode_hs256(t, VECTOR_KEY)]
    # Three of the cases carry a well-formed HEADER segment and nothing usable
    # after it; reading the header of those is legitimate (the Entra validator
    # then rejects on alg/kid). Every other case must fail the header read too.
    if not (isinstance(token, str) and token.startswith("eyJhbGciOiJIUzI1NiJ9.")):
        fns.append(codec.unverified_alg_and_kid)
    for fn in fns:
        with pytest.raises(JWTError):
            fn(token)


GARBAGE_CLAIMS = [
    ("exp_list", {"exp": [1]}), ("exp_dict", {"exp": {}}), ("exp_null", {"exp": None}),
    ("exp_string", {"exp": "soon"}), ("exp_true", {"exp": True}),
    ("exp_negative", {"exp": -1}), ("exp_zero", {"exp": 0}),
    ("iat_string", {"exp": 4102444800, "iat": "x"}), ("iat_list", {"exp": 4102444800, "iat": []}),
    ("nbf_future", {"exp": 4102444800, "nbf": 4102444799}),
    ("nbf_string", {"exp": 4102444800, "nbf": "x"}),
    ("sub_int", {"exp": 4102444800, "sub": 7}), ("sub_list", {"exp": 4102444800, "sub": ["a"]}),
    ("jti_int", {"exp": 4102444800, "jti": 7}),
    ("aud_present", {"exp": 4102444800, "aud": "someone"}),
    ("aud_empty", {"exp": 4102444800, "aud": ""}),
    ("aud_list", {"exp": 4102444800, "aud": ["a", "b"]}),
    ("payload_list", [1, 2]), ("payload_string", "x"), ("payload_null", None),
]


@pytest.mark.parametrize("name,claims", GARBAGE_CLAIMS, ids=[n for n, _ in GARBAGE_CLAIMS])
def test_correctly_signed_garbage_claims_are_refused_as_jwterror(name, claims):
    """Signed with the right key, so signature verification passes and the claim
    checks are what is being tested. Nothing but JWTError may come out: any other
    exception would be a 500 where the API promises a 401."""
    with pytest.raises(JWTError):
        codec.decode_hs256(_hs(claims, VECTOR_KEY), VECTOR_KEY)


def test_future_iat_is_not_rejected_parity_with_python_jose():
    """Deliberate parity, not an oversight: python-jose never rejected a future
    iat. See JWT_REPLACEMENT_DESIGN_AND_EVIDENCE.md, behaviour table."""
    claims = _access(iat=_now() + 3600)
    assert codec.decode_hs256(_hs(claims, VECTOR_KEY), VECTOR_KEY) == claims


BAD_KEYS = ["", b"", None, 0, "short", "k" * 31, b"k" * 31, " " * 8, ["k" * 64], {"k": "v"}]


@pytest.mark.parametrize("key", BAD_KEYS, ids=[repr(k)[:16] for k in BAD_KEYS])
def test_empty_or_short_key_never_signs(key):
    with pytest.raises(JWTError):
        codec.encode_hs256(_access(), key)


@pytest.mark.parametrize("key", BAD_KEYS, ids=[repr(k)[:16] for k in BAD_KEYS])
def test_empty_or_short_key_never_verifies(key):
    """GHSA-7jv8-hwmh-86qc shape: a token MAC'd with the same weak key the
    verifier holds. With a real HMAC over the real key it would verify; the
    codec refuses to try."""
    raw = key if isinstance(key, (str, bytes)) else ""
    token = _hs(_access(role="admin"), raw)
    with pytest.raises(JWTError):
        codec.decode_hs256(token, key)


def test_thirty_two_byte_key_is_the_floor():
    key = "k" * 32
    claims = _access()
    assert codec.decode_hs256(codec.encode_hs256(claims, key), key) == claims


def test_application_never_signs_or_verifies_with_an_empty_secret(monkeypatch):
    monkeypatch.setattr(settings, "SECRET_KEY", "")
    with pytest.raises(JWTError):
        security.create_access_token({"sub": "u", "role": "admin"})
    with pytest.raises(JWTError):
        security.create_token_pair("u", "admin")
    with pytest.raises(JWTError):
        sso._make_state("https://x.example.test/cb")
    forged = _hs(_access(role="admin"), "")
    with pytest.raises(HTTPException) as ei:
        security.decode_token(forged)
    assert ei.value.status_code == 401
    with pytest.raises(HTTPException) as ei:
        sso._check_state(_hs({"typ": "oauth_state", "exp": _now() + 60}, ""))
    assert ei.value.status_code == 400


def test_legacy_auth_module_refuses_the_placeholder_default_key(monkeypatch):
    """app/services/auth.py (unmounted legacy) reads app/config.py, whose default
    key is a 23-character placeholder. It must not sign or verify with it."""
    from app.services import auth as legacy
    monkeypatch.setattr(legacy.settings, "SECRET_KEY", "change-me-in-production")
    with pytest.raises(JWTError):
        legacy.create_token({"sub": "u"})
    with pytest.raises(HTTPException) as ei:
        legacy.decode_token(_hs(_access(), "change-me-in-production"))
    assert ei.value.status_code == 401


def test_legacy_auth_module_ignores_a_configured_algorithm(monkeypatch):
    from app.services import auth as legacy
    monkeypatch.setattr(legacy.settings, "SECRET_KEY", VECTOR_KEY)
    monkeypatch.setattr(legacy.settings, "ALGORITHM", "none")
    token = legacy.create_token({"sub": "u"})
    assert pyjwt.get_unverified_header(token)["alg"] == "HS256"
    head = _seg({"alg": "none", "typ": "JWT"})
    with pytest.raises(HTTPException) as ei:
        legacy.decode_token(f"{head}.{_seg(_access())}.")
    assert ei.value.status_code == 401


def test_the_codec_cannot_return_the_payload_of_an_unverified_token():
    """The Entra audit-mode fallback is gone, and with it the only function that
    read claims without verifying them. Nothing may bring it back quietly."""
    import ast
    import inspect

    assert not hasattr(codec, "unverified_claims")
    assert not hasattr(codec, "unverified_header")
    src = inspect.getsource(codec)
    tree = ast.parse(src)
    # no keyword or dict key named verify_signature / verify anywhere in the module's code
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword):
            assert node.arg not in ("verify", "verify_signature"), node.arg
        if isinstance(node, ast.Dict):
            for k in node.keys:
                assert not (isinstance(k, ast.Constant) and k.value == "verify_signature")
    # the one unverified read returns exactly two strings-or-None, never a mapping
    token = _hs({**_access(role="admin"), "exp": 1}, OTHER_KEY)
    assert codec.unverified_alg_and_kid(token) == ("HS256", None)


def test_unverified_alg_and_kid_exposes_nothing_else():
    import base64 as b64
    import json as _json

    def seg(obj):
        return b64.urlsafe_b64encode(_json.dumps(obj).encode()).rstrip(b"=").decode()

    hostile = {"alg": "RS256", "kid": "k1", "jku": "https://evil.example/keys", "x5u": "https://evil.example/c",
               "jwk": {"kty": "RSA", "n": "AQAB", "e": "AQAB"}, "x5c": ["AAAA"], "typ": "JWT"}
    assert codec.unverified_alg_and_kid(f"{seg(hostile)}.{seg({'sub': 'x'})}.sig") == ("RS256", "k1")
    # A kid or alg that is not a string never comes back as one: the read either
    # refuses the token (JWTError, which the validator reports as malformed) or
    # returns None in that position.
    for kid in (7, ["k1"], {"a": 1}, None, True):
        try:
            alg, got = codec.unverified_alg_and_kid(f"{seg({'alg': 'RS256', 'kid': kid})}.{seg({})}.sig")
        except JWTError:
            continue
        assert (alg, got) == ("RS256", None)
    for alg in (None, 5, ["RS256"]):
        try:
            got = codec.unverified_alg_and_kid(f"{seg({'alg': alg, 'kid': 'k'})}.{seg({})}.sig")[0]
        except JWTError:
            continue
        assert got is None


def test_the_unverified_header_read_has_exactly_one_caller():
    """It may select a key in the Entra validator and nothing else."""
    import ast
    from pathlib import Path

    app_dir = Path(codec.__file__).resolve().parents[1]
    callers = {}
    for p in app_dir.rglob("*.py"):
        if p.name == "jwt_codec.py":
            continue
        n = sum(1 for node in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
                if isinstance(node, ast.Call)
                and getattr(node.func, "id", getattr(node.func, "attr", "")) == "unverified_alg_and_kid")
        if n:
            callers[str(p.relative_to(app_dir)).replace("\\", "/")] = n
    assert callers == {"api/azure_auth_routes.py": 1}, callers


# ═══ 3. Same failures at the application boundary: status codes ══════════════════

class _User:
    def __init__(self, role, uid=None, tenant="default"):
        self.id = uid or str(uuid.uuid4())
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
        self.password_hash = "x"
        self.created_at = datetime(2026, 1, 1)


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
    """Resolves `select(User).where(User.id == <sub>)` against a dict keyed by
    id, using the statement's own bound parameter - so WHICH user comes back is
    decided by the token's `sub`, as in production, not by the fixture."""

    def __init__(self, users):
        self.users = users
        self.added = []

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


def _app_token(user, **over):
    return _hs(_access(sub=user.id, role=user.role, **over), settings.SECRET_KEY)


def _bad_tokens(user):
    """name -> bearer token that must be refused with 401."""
    good = _access(sub=user.id, role="admin")
    head, body, sig = _hs(good, settings.SECRET_KEY).split(".")
    forged = dict(good, role="admin", sub=str(uuid.uuid4()))
    return {
        "alg_none": f"{_seg({'alg': 'none', 'typ': 'JWT'})}.{body}.",
        "alg_hs512": _hs(good, settings.SECRET_KEY, alg="HS512", digest=hashlib.sha512),
        "alg_rs256_header": _hs(good, settings.SECRET_KEY, header={"alg": "RS256", "typ": "JWT"}),
        "wrong_key": _hs(good, OTHER_KEY),
        "empty_key": _hs(good, ""),
        "expired": _hs(dict(good, exp=_now() - 5), settings.SECRET_KEY),
        "missing_exp": _hs({k: v for k, v in good.items() if k != "exp"}, settings.SECRET_KEY),
        "tampered_payload": f"{head}.{_seg(forged)}.{sig}",
        "malformed": "not.a.jwt",
        "aud_present": _hs(dict(good, aud="other-service"), settings.SECRET_KEY),
        "sub_not_string": _hs(dict(good, sub=12345), settings.SECRET_KEY),
        "exp_garbage": _hs(dict(good, exp={"$gt": 0}), settings.SECRET_KEY),
    }


BAD_NAMES = ["alg_none", "alg_hs512", "alg_rs256_header", "wrong_key", "empty_key", "expired",
             "missing_exp", "tampered_payload", "malformed", "aud_present", "sub_not_string",
             "exp_garbage"]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_decode_token_maps_every_failure_to_401(name):
    user = _User("admin")
    with pytest.raises(HTTPException) as ei:
        security.decode_token(_bad_tokens(user)[name])
    assert ei.value.status_code == 401
    assert ei.value.detail == "Invalid or expired token"


@pytest.fixture
def http(client):
    """An HTTP caller against the real app with the user table stubbed."""
    users = {}

    async def _override():
        yield _Session(users)

    app.dependency_overrides[get_db] = _override
    from app.core import rate_limiter as rl
    rl._request_log.clear()
    rl._burst_log.clear()

    def call(method, path, token=None, **kw):
        if token is not None:
            kw.setdefault("headers", {})["Authorization"] = f"Bearer {token}"
        return client.request(method, path, **kw)

    call.users = users
    yield call
    app.dependency_overrides.pop(get_db, None)


VIEWER_ROUTE = "/api/tefca/rce/delivery-jobs"       # floor: viewer (require_role)
ADMIN_ROUTE = "/api/admin/health"                   # floor: admin  (require_role)
ME_ROUTE = "/api/auth/me"                           # get_current_user


@pytest.mark.parametrize("name", BAD_NAMES)
@pytest.mark.parametrize("path", [VIEWER_ROUTE, ADMIN_ROUTE, ME_ROUTE])
def test_http_bad_token_is_401_on_role_gated_and_plain_routes(http, path, name):
    admin = _User("admin")
    http.users[admin.id] = admin
    r = http("GET", path, _bad_tokens(admin)[name])
    assert r.status_code == 401, (path, name, r.status_code, r.text[:200])


def test_http_good_token_for_the_same_user_is_accepted(http):
    """The control for the test above: same user, same routes, valid token."""
    admin = _User("admin")
    http.users[admin.id] = admin
    for path in (VIEWER_ROUTE, ADMIN_ROUTE):
        r = http("GET", path, _app_token(admin))
        assert r.status_code not in (401, 403), (path, r.status_code, r.text[:200])
    r = http("GET", ME_ROUTE, _app_token(admin))
    assert r.status_code == 200 and r.json()["email"] == admin.email, r.text[:200]


def test_http_python_jose_minted_access_token_authenticates(http, vector_key):
    claims, token = JOSE_VECTORS["access"]
    user = _User("reviewer", uid=claims["sub"])
    http.users[user.id] = user
    r = http("GET", ME_ROUTE, token)
    assert r.status_code == 200, r.text[:200]
    assert r.json()["email"] == user.email


def test_http_verify_email_bad_token_is_400(http):
    for token in ("not.a.jwt", _hs({"sub": "u", "type": "email_verification",
                                    "exp": _now() + 60}, OTHER_KEY),
                  _hs({"sub": "u", "type": "email_verification", "exp": _now() - 60},
                      settings.SECRET_KEY)):
        r = http("POST", "/api/auth/verify-email", json={"token": token})
        assert r.status_code == 400, (r.status_code, r.text[:200])


def test_http_reset_password_bad_token_is_400(http):
    for token in ("not.a.jwt", _hs({"sub": "u", "type": "password_reset",
                                    "exp": _now() + 60}, OTHER_KEY),
                  f"{_seg({'alg': 'none'})}.{_seg({'sub': 'u', 'type': 'password_reset', 'exp': _now() + 60})}."):
        r = http("POST", "/api/auth/reset-password",
                 json={"token": token, "new_password": "Str0ng!Passw0rd#2026"})
        assert r.status_code == 400, (r.status_code, r.text[:200])


def test_http_refresh_bad_token_is_401_and_access_token_is_400(http):
    user = _User("viewer")
    http.users[user.id] = user
    r = http("POST", "/api/auth/refresh", json={"refresh_token": _hs(_access(), OTHER_KEY)})
    assert r.status_code == 401
    r = http("POST", "/api/auth/refresh", json={"refresh_token": _app_token(user)})
    assert r.status_code == 400
    r = http("POST", "/api/auth/refresh",
             json={"refresh_token": _app_token(user, type="refresh")})
    assert r.status_code == 200 and r.json()["access_token"]


def test_sso_state_failures_are_400():
    for token in ("not.a.jwt", _hs({"typ": "oauth_state", "exp": _now() + 60}, OTHER_KEY),
                  _hs({"typ": "oauth_state", "exp": _now() - 60}, settings.SECRET_KEY),
                  _hs({"typ": "access", "exp": _now() + 60}, settings.SECRET_KEY)):
        with pytest.raises(HTTPException) as ei:
            sso._check_state(token)
        assert ei.value.status_code == 400


# ═══ 4. RBAC denial and cross-user / cross-tenant denial ═════════════════════════

def test_rbac_token_role_claim_cannot_raise_privilege(http):
    """A correctly signed token that SAYS admin, for a user whose database role is
    viewer: the database decides, and the admin route answers 403."""
    viewer = _User("viewer")
    http.users[viewer.id] = viewer
    token = _hs(_access(sub=viewer.id, role="admin"), settings.SECRET_KEY)
    r = http("GET", ADMIN_ROUTE, token)
    assert r.status_code == 403, (r.status_code, r.text[:200])
    body = r.json()
    assert body["required_role"] == "admin" and body["current_role"] == "viewer"
    assert http("GET", VIEWER_ROUTE, token).status_code not in (401, 403)


@pytest.mark.parametrize("role", ["viewer", "contributor", "manager", "reviewer",
                                  "senior_analyst", "qalead", "program_manager"])
async def test_rbac_every_role_below_admin_is_denied_the_admin_gate(role):
    user = _User(role)
    with pytest.raises(HTTPException) as ei:
        await security.require_role("admin")(creds=_creds(_app_token(user)),
                                              db=_Session({user.id: user}))
    assert ei.value.status_code == 403


async def test_rbac_unknown_role_is_denied_even_the_lowest_gate():
    user = _User("superuser-typo")
    with pytest.raises(HTTPException) as ei:
        await security.require_role("viewer")(creds=_creds(_app_token(user)),
                                               db=_Session({user.id: user}))
    assert ei.value.status_code == 403


async def test_rbac_disabled_account_with_a_valid_token_is_denied():
    user = _User("admin")
    user.is_active = False
    for dep in (security.get_current_user, security.require_role("viewer")):
        with pytest.raises(HTTPException) as ei:
            await dep(creds=_creds(_app_token(user)), db=_Session({user.id: user}))
        assert ei.value.status_code == 403


async def test_revoked_session_token_is_denied():
    user = _User("reviewer")
    user.tokens_revoked_at = datetime.utcnow()
    old = _app_token(user, iat=_now() - 3600)
    with pytest.raises(HTTPException) as ei:
        await security.get_current_user(creds=_creds(old), db=_Session({user.id: user}))
    assert ei.value.status_code == 401


async def test_cross_user_a_token_resolves_only_its_own_subject():
    """Two users in two tenants. A's token yields A and never B; B's identity can
    only be reached with a token whose signed `sub` is B."""
    a = _User("reviewer", tenant="tenant_a")
    b = _User("admin", tenant="tenant_b")
    db = _Session({a.id: a, b.id: b})
    got = await security.get_current_user(creds=_creds(_app_token(a)), db=db)
    assert got is a and got.tenant_id == "tenant_a"

    # A rewrites the payload to name B, keeping A's signature.
    head, body, sig = _app_token(a).split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    claims["sub"] = b.id
    with pytest.raises(HTTPException) as ei:
        await security.get_current_user(creds=_creds(f"{head}.{_seg(claims)}.{sig}"), db=db)
    assert ei.value.status_code == 401

    # A signs a token for B with a key A controls.
    with pytest.raises(HTTPException) as ei:
        await security.get_current_user(
            creds=_creds(_hs(_access(sub=b.id, role="admin"), OTHER_KEY)), db=db)
    assert ei.value.status_code == 401

    # A's valid token cannot pass B's admin gate.
    with pytest.raises(HTTPException) as ei:
        await security.require_role("admin")(creds=_creds(_app_token(a)), db=db)
    assert ei.value.status_code == 403


async def test_token_for_a_user_that_does_not_exist_is_401():
    ghost = _User("admin")
    for dep in (security.get_current_user, security.require_role("viewer")):
        with pytest.raises(HTTPException) as ei:
            await dep(creds=_creds(_app_token(ghost)), db=_Session({}))
        assert ei.value.status_code == 401


def test_cross_tenant_claim_cannot_be_forged_and_access_is_denied():
    from starlette.requests import Request

    from app.core.tenant import DEFAULT_TENANT, TenantContext, get_tenant_id_from_token

    def req(token):
        return Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})

    genuine = _hs(_access(tenant_id="tenant_a"), settings.SECRET_KEY)
    assert get_tenant_id_from_token(req(genuine)) == "tenant_a"
    for forged in (_hs(_access(tenant_id="tenant_b"), OTHER_KEY),
                   f"{_seg({'alg': 'none', 'typ': 'JWT'})}.{_seg(_access(tenant_id='tenant_b'))}.",
                   _hs(_access(tenant_id="tenant_b", exp=_now() - 5), settings.SECRET_KEY)):
        assert get_tenant_id_from_token(req(forged)) == DEFAULT_TENANT
    with pytest.raises(HTTPException) as ei:
        TenantContext("tenant_a").validate_access("tenant_b")
    assert ei.value.status_code == 403
    TenantContext("tenant_a").validate_access("tenant_a")


# ═══ 5. RS256 (Entra ID token) ═══════════════════════════════════════════════════

AUD = "22222222-2222-2222-2222-222222222222"
TID = "11111111-1111-1111-1111-111111111111"
ISS = f"https://login.microsoftonline.com/{TID}/v2.0"
KID = "codec-kid-1"


def _key_material(key):
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk.update({"kid": KID, "use": "sig"})
    return key, pem, jwk


def _rsa():
    return _key_material(rsa.generate_private_key(public_exponent=65537, key_size=2048))


RSA_KEY, RSA_PEM, RSA_JWK = _rsa()
_, OTHER_RSA_PEM, _ = _rsa()

# The deliberately WEAK key for the "key too small" cases. Nothing generates a
# weak key at run time: this is one fixed, published, throwaway 1024-bit RSA
# pair written out as its two primes. It protects nothing, was created for this
# file and must never be used outside it. It has to be a genuine pair, because
# the tokens for those cases are signed with it, so that the ONLY thing wrong
# with them is the size of the key (see the control test below).
_WEAK_TEST_ONLY_P = int(
    "f0d76f4b2634b04c0f326f0e57a9f8f2e855d8583521e1bc19c54462dbc269ba"
    "fa077eb85c2161caaed493e2ff6293cb948397cdbb151a4794a0629df2419f77", 16)
_WEAK_TEST_ONLY_Q = int(
    "cabe9941cbcd47a011c07a9b52b49665d416c8bbdc67c78a7d1e36dacf2b7c6a"
    "e5fc0d81dda4a37324a499a533204834e75a93fd6d91f9bf7635f9d784b732bb", 16)


def _weak_test_only_pair():
    p, q, e = _WEAK_TEST_ONLY_P, _WEAK_TEST_ONLY_Q, 65537
    d = pow(e, -1, (p - 1) * (q - 1))
    numbers = rsa.RSAPrivateNumbers(
        p=p, q=q, d=d, dmp1=rsa.rsa_crt_dmp1(d, p), dmq1=rsa.rsa_crt_dmq1(d, q),
        iqmp=rsa.rsa_crt_iqmp(p, q), public_numbers=rsa.RSAPublicNumbers(e=e, n=p * q))
    return _key_material(numbers.private_key())


SMALL_RSA_KEY, SMALL_RSA_PEM, SMALL_RSA_JWK = _weak_test_only_pair()


def test_the_weak_fixture_really_is_a_1024_bit_key():
    """The negative cases below mean nothing unless this key is what it claims."""
    assert SMALL_RSA_KEY.key_size == 1024 < codec.MIN_RSA_KEY_BITS
    assert RSA_KEY.key_size >= codec.MIN_RSA_KEY_BITS
    with pytest.raises(JWTError, match="adequate size"):
        codec._rsa_public_key(SMALL_RSA_JWK)
    assert codec._rsa_public_key(RSA_JWK).key_size == 2048


def _idc(**over):
    c = {"iss": ISS, "aud": AUD, "tid": TID, "sub": "abc", "exp": _now() + 600,
         "nbf": _now() - 5, "iat": _now() - 5, "nonce": "N1",
         "preferred_username": "user@example.com"}
    c.update(over)
    return {k: v for k, v in c.items() if v is not None}


def _idt(claims=None, pem=RSA_PEM, **headers):
    return pyjwt.encode(claims or _idc(), pem, algorithm="RS256", headers={"kid": KID, **headers})


def _rs(token, jwk=RSA_JWK, audience=AUD, issuer=ISS, leeway=120):
    return codec.decode_rs256_jwk(token, jwk, audience=audience, issuer=issuer, leeway=leeway)


def test_rs256_valid_token_is_accepted():
    assert _rs(_idt())["tid"] == TID


def _public_key_encodings():
    pub = RSA_KEY.public_key()
    spki_pem = pub.public_bytes(serialization.Encoding.PEM,
                                serialization.PublicFormat.SubjectPublicKeyInfo)
    return {
        "spki_pem": spki_pem,
        "spki_pem_stripped": spki_pem.strip(),
        "spki_pem_crlf": spki_pem.replace(b"\n", b"\r\n"),
        "spki_pem_one_line": spki_pem.replace(b"\n", b""),
        "spki_der": pub.public_bytes(serialization.Encoding.DER,
                                     serialization.PublicFormat.SubjectPublicKeyInfo),
        "pkcs1_pem": pub.public_bytes(serialization.Encoding.PEM,
                                      serialization.PublicFormat.PKCS1),
        "pkcs1_der": pub.public_bytes(serialization.Encoding.DER,
                                      serialization.PublicFormat.PKCS1),
        "openssh": pub.public_bytes(serialization.Encoding.OpenSSH,
                                    serialization.PublicFormat.OpenSSH),
        "jwk_json": json.dumps(RSA_JWK).encode(),
        "modulus_bytes": base64.urlsafe_b64decode(RSA_JWK["n"] + "=" * (-len(RSA_JWK["n"]) % 4)),
    }


CONFUSION_FORMS = sorted(_public_key_encodings())


@pytest.mark.parametrize("form", CONFUSION_FORMS)
@pytest.mark.parametrize("header_alg", ["HS256", "RS256"])
def test_rs256_algorithm_confusion_public_key_as_hmac_secret_is_rejected(form, header_alg):
    """The GHSA-3qf3-8w2g-rqmx / GHSA-ffc3-869f-jxw9 attack: MAC a token with the
    PUBLIC key (in every encoding an attacker might guess the verifier holds) and
    present it to the RS256 verifier, with the header saying HS256 or lying RS256."""
    secret = _public_key_encodings()[form]
    token = _hs(_idc(preferred_username="admin@example.com"), secret,
                header={"alg": header_alg, "typ": "JWT", "kid": KID})
    with pytest.raises(JWTError):
        _rs(token)


@pytest.mark.parametrize("form", CONFUSION_FORMS)
async def test_rs256_algorithm_confusion_is_rejected_by_the_id_token_validator(form, monkeypatch):
    monkeypatch.setattr(sso, "CLIENT_ID", AUD)
    monkeypatch.setattr(sso, "TENANT_ID", TID)
    monkeypatch.setattr(sso, "AUTHORITY", f"https://login.microsoftonline.com/{TID}")
    sso._jwks_cache.update({"keys": {KID: RSA_JWK}, "fetched_at": time.monotonic(),
                            "last_attempt_at": time.monotonic(), "last_attempt_ok": True})
    secret = _public_key_encodings()[form]
    for header_alg, reason in (("HS256", "bad_alg"), ("RS256", "invalid_jwterror")):
        token = _hs(_idc(), secret, header={"alg": header_alg, "typ": "JWT", "kid": KID})
        with pytest.raises(sso.IdTokenError) as ei:
            await sso.validate_id_token(token, "N1")
        assert ei.value.reason == reason
    sso._jwks_cache.update({"keys": {}, "fetched_at": 0.0})


def test_rs256_alg_none_is_rejected():
    token = f"{_seg({'alg': 'none', 'typ': 'JWT', 'kid': KID})}.{_seg(_idc())}."
    with pytest.raises(JWTError):
        _rs(token)


@pytest.mark.parametrize("alg", ["RS384", "RS512", "PS256"])
def test_rs256_other_rsa_algorithms_are_rejected(alg):
    token = pyjwt.encode(_idc(), RSA_PEM, algorithm=alg, headers={"kid": KID})
    with pytest.raises(JWTError):
        _rs(token)


def _bad_jwks():
    ec_key = ec.generate_private_key(ec.SECP256R1())
    private = RSAAlgorithm.to_jwk(RSA_KEY, as_dict=True)
    return {
        "oct": {"kty": "oct", "k": _b64(b"k" * 32), "kid": KID},
        "oct_empty": {"kty": "oct", "k": "", "kid": KID},
        "ec": dict(ECAlgorithm.to_jwk(ec_key.public_key(), as_dict=True), kid=KID),
        "rsa_private": dict(private, kid=KID),
        "rsa_1024": SMALL_RSA_JWK,
        "use_enc": dict(RSA_JWK, use="enc"),
        "alg_hs256": dict(RSA_JWK, alg="HS256"),
        "no_kty": {k: v for k, v in RSA_JWK.items() if k != "kty"},
        "no_n": {k: v for k, v in RSA_JWK.items() if k != "n"},
        "n_garbage": dict(RSA_JWK, n="!!!"),
        "not_a_dict": "RSA",
        "none": None,
        "pem_string": RSA_KEY.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode(),
    }


BAD_JWK_NAMES = sorted(_bad_jwks())


@pytest.mark.parametrize("name", BAD_JWK_NAMES)
def test_rs256_refuses_any_key_that_is_not_an_adequate_rsa_public_jwk(name):
    token = _idt(pem=SMALL_RSA_PEM) if name == "rsa_1024" else _idt()
    with pytest.raises(JWTError):
        _rs(token, jwk=_bad_jwks()[name])


def test_rs256_small_key_control_the_signature_itself_is_valid():
    """Without this, the 1024-bit case above could pass merely because the
    signature did not match. Raw PyJWT, no size enforcement, same token and key:
    it verifies - so the codec's refusal is the size check and nothing else."""
    key = RSAAlgorithm.from_jwk({"kty": "RSA", "n": SMALL_RSA_JWK["n"], "e": SMALL_RSA_JWK["e"]})
    with pytest.warns(Warning):
        got = pyjwt.decode(_idt(pem=SMALL_RSA_PEM), key, algorithms=["RS256"], audience=AUD,
                           issuer=ISS)
    assert got["tid"] == TID


@pytest.mark.parametrize("audience,issuer", [("", ISS), (AUD, ""), (None, ISS), (AUD, None),
                                             ([AUD], ISS)])
def test_rs256_refuses_to_verify_without_a_configured_audience_and_issuer(audience, issuer):
    with pytest.raises(JWTError):
        _rs(_idt(), audience=audience, issuer=issuer)


# (case, claims/key override, exact class). The partition is python-jose 3.5.0's,
# recorded before removal; the Entra log line derives its reason code from it.
def _rs_cases():
    return [
        ("wrong_key", dict(pem=OTHER_RSA_PEM), JWTError),
        ("expired", dict(claims=_idc(exp=_now() - 3600)), ExpiredSignatureError),
        ("nbf_future", dict(claims=_idc(nbf=_now() + 3600)), JWTClaimsError),
        ("wrong_aud", dict(claims=_idc(aud="someone-else")), JWTClaimsError),
        ("wrong_iss", dict(claims=_idc(iss="https://login.microsoftonline.com/x/v2.0")), JWTClaimsError),
        ("missing_exp", dict(claims=_idc(exp=None)), JWTError),
        ("missing_iss", dict(claims=_idc(iss=None)), JWTError),
        ("missing_aud", dict(claims=_idc(aud=None)), JWTError),
        ("missing_sub", dict(claims=_idc(sub=None)), JWTError),
        ("sub_not_string", dict(claims=_idc(sub=5)), JWTClaimsError),
        ("iat_not_numeric", dict(claims=_idc(iat="abc")), JWTClaimsError),
    ]


RS_CASE_NAMES = [c[0] for c in _rs_cases()]


@pytest.mark.parametrize("case", RS_CASE_NAMES)
def test_rs256_failure_classes_are_the_partition_the_log_reason_depends_on(case):
    _, kw, expected = next(c for c in _rs_cases() if c[0] == case)
    with pytest.raises(JWTError) as ei:
        _rs(_idt(**kw))
    assert type(ei.value) is expected, (case, type(ei.value).__name__)


@pytest.mark.parametrize("case", RS_CASE_NAMES)
def test_rs256_failure_classes_match_python_jose_live(case):
    """Where python-jose is still installed, ask it directly."""
    jose_jwt = pytest.importorskip("jose.jwt")
    from jose.exceptions import JWTError as JoseJWTError
    _, kw, expected = next(c for c in _rs_cases() if c[0] == case)
    with pytest.raises(JoseJWTError) as ei:
        jose_jwt.decode(_idt(**kw), RSA_JWK, algorithms=["RS256"], audience=AUD, issuer=ISS,
                        options={"require_exp": True, "require_iss": True, "require_aud": True,
                                 "require_sub": True, "leeway": 120})
    assert type(ei.value).__name__ == expected.__name__


def test_rs256_future_iat_beyond_leeway_is_now_rejected_documented_change():
    """Stricter than python-jose, which ignored a future iat. Inside the leeway
    it is still accepted."""
    assert _rs(_idt(_idc(iat=_now() + 60)))["sub"] == "abc"
    with pytest.raises(JWTClaimsError):
        _rs(_idt(_idc(iat=_now() + 3600)))


@pytest.fixture
def entra(monkeypatch):
    monkeypatch.setattr(sso, "CLIENT_ID", AUD)
    monkeypatch.setattr(sso, "CLIENT_SECRET", "s")
    monkeypatch.setattr(sso, "TENANT_ID", TID)
    monkeypatch.setattr(sso, "AUTHORITY", f"https://login.microsoftonline.com/{TID}")
    sso._jwks_cache.update({"keys": {}, "fetched_at": 0.0, "last_attempt_at": 0.0,
                            "last_attempt_ok": True})
    served = {"keys": [RSA_JWK]}

    async def fake_jwks():
        return list(served["keys"])

    monkeypatch.setattr(sso, "_fetch_jwks", fake_jwks)
    yield served
    sso._jwks_cache.update({"keys": {}, "fetched_at": 0.0, "last_attempt_at": 0.0,
                            "last_attempt_ok": True})


REASONS = [
    ("wrong_key", "invalid_jwterror"), ("expired", "invalid_expiredsignatureerror"),
    ("nbf_future", "invalid_jwtclaimserror"), ("wrong_aud", "invalid_jwtclaimserror"),
    ("wrong_iss", "invalid_jwtclaimserror"), ("missing_exp", "invalid_jwterror"),
    ("missing_iss", "invalid_jwterror"), ("missing_aud", "invalid_jwterror"),
    ("missing_sub", "invalid_jwterror"),
]


@pytest.mark.parametrize("case,reason", REASONS, ids=[c for c, _ in REASONS])
async def test_id_token_validator_reason_codes_are_stable(entra, case, reason):
    _, kw, _cls = next(c for c in _rs_cases() if c[0] == case)
    with pytest.raises(sso.IdTokenError) as ei:
        await sso.validate_id_token(_idt(**kw), "N1")
    assert ei.value.reason == reason and ei.value.status == 403


async def test_id_token_validator_rejects_a_non_rsa_key_published_under_the_kid(entra):
    """If the JWKS ever served a symmetric or private key under the token's kid,
    the validator must refuse it rather than verify with it."""
    for name in ("oct", "ec", "rsa_private", "rsa_1024"):
        entra["keys"] = [dict(_bad_jwks()[name], kid=KID)]
        sso._jwks_cache.update({"keys": {}, "fetched_at": 0.0})
        token = _idt(pem=SMALL_RSA_PEM) if name == "rsa_1024" else _idt()
        with pytest.raises(sso.IdTokenError) as ei:
            await sso.validate_id_token(token, "N1")
        assert ei.value.reason == "invalid_jwterror", name


# ═══ 6. Structure ════════════════════════════════════════════════════════════════

def test_no_module_under_app_imports_a_jwt_library_except_the_codec():
    offenders = []
    for path in (REPO / "app").rglob("*.py"):
        if path.name == "jwt_codec.py" and path.parent.name == "core":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            for name in names:
                if name.split(".")[0] in ("jwt", "jose"):
                    offenders.append(f"{path.relative_to(REPO)}:{node.lineno} {name}")
    assert offenders == []


def test_codec_exposes_no_algorithm_parameter():
    """The allow-list is a literal inside the codec. If a function ever grows an
    `algorithm(s)` argument, a caller could widen it."""
    import inspect
    for fn in (codec.encode_hs256, codec.decode_hs256, codec.decode_rs256_jwk,
               codec.unverified_alg_and_kid):
        params = inspect.signature(fn).parameters
        assert not [p for p in params if "alg" in p.lower()], fn.__name__


def test_requirements_pin_pyjwt_past_the_known_advisories_and_drop_python_jose():
    lines = [ln.split("#")[0].strip().lower()
             for ln in (REPO / "requirements.txt").read_text(encoding="utf-8").splitlines()]
    lines = [ln for ln in lines if ln]
    assert not [ln for ln in lines if ln.startswith(("python-jose", "ecdsa", "rsa=="))]
    pins = [ln for ln in lines if ln.startswith("pyjwt")]
    assert len(pins) == 1 and pins[0].startswith("pyjwt[crypto]=="), pins
    version = tuple(int(p) for p in pins[0].split("==")[1].split("."))
    # <= 2.13.0: GHSA-ffc3-869f-jxw9. 2.14.0: GHSA-42vr-xj54-vc7v, GHSA-x33g-cr3x-6449.
    assert version >= (2, 15, 0), version


def test_installed_pyjwt_is_not_in_a_known_affected_range():
    assert tuple(int(p) for p in pyjwt.__version__.split(".")[:3]) >= (2, 15, 0)


# ── encode: a claim that cannot be serialised is this module's error, not a bare TypeError ──

@pytest.mark.parametrize("value", [uuid.UUID("0f8fad5b-d9cb-469f-a165-70867728950e"), {1, 2}, object(), b"raw"])
def test_encode_reports_an_unserialisable_claim_as_jwt_error(value):
    with pytest.raises(JWTError) as caught:
        codec.encode_hs256({"sub": "s", "exp": 4102444800, "extra": value}, VECTOR_KEY)
    assert type(caught.value) is JWTError
    assert str(caught.value) == "claims are not JSON serialisable"
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_encode_of_serialisable_claims_is_unchanged_by_that_handling():
    claims = {"sub": "0f8fad5b-d9cb-469f-a165-70867728950e", "exp": 4102444800, "type": "access"}
    token = codec.encode_hs256(claims, VECTOR_KEY)
    assert codec.decode_hs256(token, VECTOR_KEY) == claims

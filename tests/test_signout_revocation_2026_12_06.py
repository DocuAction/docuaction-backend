"""Sign-out ends the session on the server.

After `POST /api/auth/logout` the access token and the refresh token that were
in use must both be refused, on a plain authenticated route, on a role-gated
route and on the refresh route. A sign-in made straight afterwards must give a
session that works.

These tests go through HTTP (routing, middleware, the real dependencies and the
real token code). Only the database session is replaced, by an in-memory one
holding a single synthetic account, so they run with or without a database.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta

import pytest

from app.core import security
from app.core.database import get_db
from app.core.security import _token_revoked, create_token_pair, hash_password
from app.models.database import User

pytestmark = [pytest.mark.regression, pytest.mark.security]

PASSWORD = "synthetic-Passw0rd-for-tests"
ROLE_GATED = "/api/tefca/rce/delivery-jobs?limit=1"


class _Result:
    def __init__(self, user):
        self._user = user

    def scalar_one_or_none(self):
        return self._user

    def scalar(self):
        return 0


class _Session:
    """Stands in for the request's database session: one account, no storage."""

    def __init__(self, user):
        self.user = user

    async def execute(self, *_args, **_kwargs):
        return _Result(self.user)

    def add(self, _obj):
        pass

    async def commit(self):
        pass

    async def rollback(self):
        pass

    async def flush(self):
        pass

    async def refresh(self, _obj):
        pass


def _account(role="reviewer"):
    return User(
        id=uuid.uuid4(), role=role, is_active=True, is_verified=True, status="active",
        email=f"signout-{uuid.uuid4().hex[:8]}@synthetic-test.docuaction.invalid",
        password_hash=hash_password(PASSWORD), full_name="SYNTHETIC Sign-out",
        company="SYNTHETIC", plan="free", allowed_modules=[],
        tokens_revoked_at=None, created_at=datetime.utcnow(),
    )


@pytest.fixture
def account(client):
    from app.main import app

    user = _account()

    async def _fake_db():
        yield _Session(user)

    app.dependency_overrides[get_db] = _fake_db
    try:
        yield user
    finally:
        app.dependency_overrides.pop(get_db, None)


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _wait_for_fresh_second(headroom=0.6):
    """Return just after a wall-clock second has started, so that what follows
    happens inside one second."""
    while True:
        now = time.time()
        if now - int(now) < 1.0 - headroom:
            return
        time.sleep(0.02)


def _wait_for_next_second():
    start = int(time.time())
    while int(time.time()) == start:
        time.sleep(0.02)


def _assert_session_ended(client, tokens):
    me = client.get("/api/auth/me", headers=_bearer(tokens["access_token"]))
    assert me.status_code == 401, "the signed-out access token still opens /api/auth/me"
    gated = client.get(ROLE_GATED, headers=_bearer(tokens["access_token"]))
    assert gated.status_code == 401, "the signed-out access token still passes a role gate"
    renewed = client.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert renewed.status_code == 401, "the signed-out refresh token still renews the session"
    assert "access_token" not in renewed.text


def test_sign_out_ends_a_session_started_earlier(client, account):
    tokens = create_token_pair(str(account.id), account.role, account.email)
    assert client.get("/api/auth/me", headers=_bearer(tokens["access_token"])).status_code == 200
    _wait_for_next_second()

    out = client.post("/api/auth/logout", headers=_bearer(tokens["access_token"]))

    assert out.status_code == 200
    assert out.json() == {"status": "logged_out"}
    assert account.tokens_revoked_at is not None
    _assert_session_ended(client, tokens)


def test_sign_out_ends_a_session_started_in_the_same_second(client, account):
    """A session that was renewed or started moments before sign-out is ended
    too: the tokens carry a whole-second issue time."""
    _wait_for_fresh_second()
    tokens = create_token_pair(str(account.id), account.role, account.email)

    out = client.post("/api/auth/logout", headers=_bearer(tokens["access_token"]))

    assert out.status_code == 200
    _assert_session_ended(client, tokens)


def test_sign_out_without_a_valid_token_changes_nothing(client, account):
    out = client.post("/api/auth/logout", headers=_bearer("not.a.token"))
    assert out.status_code == 401
    assert account.tokens_revoked_at is None

    tokens = create_token_pair(str(account.id), account.role, account.email)
    out = client.post("/api/auth/logout", headers=_bearer(tokens["refresh_token"]))
    assert out.status_code == 401, "a refresh token is not a sign-out credential"
    assert account.tokens_revoked_at is None


def test_sign_in_straight_after_sign_out_gives_a_working_session(client, account):
    _wait_for_fresh_second()
    old = create_token_pair(str(account.id), account.role, account.email)
    assert client.post("/api/auth/logout", headers=_bearer(old["access_token"])).status_code == 200

    signed_in = client.post("/api/auth/login", json={"email": account.email, "password": PASSWORD})

    assert signed_in.status_code == 200
    new = signed_in.json()
    assert client.get("/api/auth/me", headers=_bearer(new["access_token"])).status_code == 200
    renewed = client.post("/api/auth/refresh", json={"refresh_token": new["refresh_token"]})
    assert renewed.status_code == 200
    _assert_session_ended(client, old)


# ── the comparison itself ────────────────────────────────────────────────────

class _Holder:
    def __init__(self, revoked_at):
        self.tokens_revoked_at = revoked_at


@pytest.mark.parametrize("fraction", [0, 1, 500_000, 999_999])
def test_a_token_issued_in_the_second_of_the_revocation_is_revoked(fraction):
    second = datetime(2026, 12, 6, 10, 0, 0)
    issued = int((second - datetime(1970, 1, 1)).total_seconds())
    holder = _Holder(second.replace(microsecond=fraction))
    assert _token_revoked(holder, {"iat": issued}) is True
    assert _token_revoked(holder, {"iat": issued - 1}) is True
    assert _token_revoked(holder, {"iat": issued + 1}) is False


def test_no_revocation_recorded_means_nothing_is_revoked():
    assert _token_revoked(_Holder(None), {"iat": 1}) is False


# ── sign-in waits out the second of a revocation ─────────────────────────────

async def test_the_wait_is_skipped_when_no_revocation_is_recent(monkeypatch):
    slept = []

    async def _sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(security.asyncio, "sleep", _sleep)
    await security.wait_out_revocation_second(_Holder(None))
    await security.wait_out_revocation_second(_Holder(datetime.utcnow() - timedelta(seconds=2)))
    assert slept == []


async def test_the_wait_is_bounded_when_the_clock_does_not_move_on(monkeypatch):
    """A sleep that returns at once never lets the second end; the wait still
    stops, after a fixed number of sleeps."""
    slept = []

    async def _sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(security.asyncio, "sleep", _sleep)
    far = datetime.utcnow() + timedelta(hours=1)
    await security.wait_out_revocation_second(_Holder(far))
    assert 1 <= len(slept) <= security.REVOCATION_WAIT_MAX_SLEEPS
    assert all(0 < s <= security.REVOCATION_WAIT_LIMIT for s in slept)
    assert security.REVOCATION_WAIT_LIMIT <= 1.1


async def test_a_real_wait_for_a_future_revocation_time_stops_at_the_limit():
    started = time.monotonic()
    await security.wait_out_revocation_second(_Holder(datetime.utcnow() + timedelta(hours=1)))
    assert time.monotonic() - started <= security.REVOCATION_WAIT_LIMIT + 0.5


async def test_the_clock_is_checked_again_after_a_sleep_that_returned_early(monkeypatch):
    """The first sleep returns at once. The wait must notice that the second
    of the revocation has not ended, sleep again, and return only once it has:
    a token issued straight afterwards is then not revoked."""
    real_sleep = security.asyncio.sleep
    calls = []

    async def _sleep(seconds):
        calls.append(seconds)
        if len(calls) > 1:
            await real_sleep(seconds)

    monkeypatch.setattr(security.asyncio, "sleep", _sleep)
    _wait_for_fresh_second()
    holder = _Holder(datetime.utcnow())

    await security.wait_out_revocation_second(holder)

    assert len(calls) >= 2, "the wait returned after one sleep without looking at the clock"
    assert datetime.utcnow().replace(microsecond=0) > holder.tokens_revoked_at.replace(microsecond=0)
    token = create_token_pair(str(uuid.uuid4()), "reviewer", "x@synthetic-test.docuaction.invalid")
    payload = security.decode_token(token["access_token"])
    assert _token_revoked(holder, payload) is False


async def test_a_real_wait_ends_after_the_second_of_the_revocation():
    _wait_for_fresh_second()
    holder = _Holder(datetime.utcnow())
    started = time.monotonic()

    await security.wait_out_revocation_second(holder)

    assert time.monotonic() - started <= security.REVOCATION_WAIT_LIMIT + 0.5
    assert datetime.utcnow().replace(microsecond=0) > holder.tokens_revoked_at.replace(microsecond=0)

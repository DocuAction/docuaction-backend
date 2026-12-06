"""Shared pytest fixtures.

TWO THINGS THIS FILE EXISTS TO HANDLE

1. Import-time configuration. app.main refuses to import without SECRET_KEY (64
   char minimum), DATABASE_URL, and ALLOWED_HOSTS. These are set here before the
   import so a developer can run the suite without a .env, and so CI does not need
   production values to run tests that never touch a database.

2. Database availability. Most of this suite tests the request boundary - routing,
   authentication, authorization, headers - which does not need a database. A
   smaller set does. Rather than fail the whole suite on a machine with no
   Postgres, the db_required fixture skips those with an explicit reason. A skip
   that names its cause is honest; a suite that cannot run at all gets ignored,
   and a suite that silently passes because it tested nothing is worse than both.

TestClient is deliberately constructed WITHOUT the context-manager form. Starlette
only runs lifespan startup inside `with TestClient(app)`, and startup calls
create_all() against the real database. Plain construction gives a client that
exercises routing and middleware without provisioning schema anywhere.
"""

from __future__ import annotations

import os
import sys
import socket
from urllib.parse import unquote, urlparse

import pytest

# Must precede the app import.
os.environ.setdefault("SECRET_KEY", "t" * 64)
os.environ.setdefault("ALLOWED_HOSTS", "*")
os.environ.setdefault("ENABLE_OPENAPI", "true")
os.environ.setdefault(
    "DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1:5432/test"
)

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402

# Every TestClient request runs the app on its own short-lived event loop, but
# the async engine's connection pool is module-level and outlives it. A pooled
# connection opened by one test gets handed to the next, where awaiting it fails
# with "Event loop is closed" - which surfaces as a 500 and reads as an
# application bug. Which test takes the hit depends on collection order, so the
# failure moves around as tests are added. NullPool keeps a connection's life
# inside the request that opened it, so nothing crosses a loop boundary. This is
# a test-harness concern only; production keeps the real pool.
#
# There are two engines: app.database.engine, and the lazily-built one behind
# app.core.database.get_db - which is the one the auth routes actually use. Both
# are switched, and the lazy one is forced into existence first so it does not
# come back later with the default pool.
def _use_null_pool() -> None:
    from sqlalchemy.pool import NullPool

    engines = []
    try:
        from app.core import database as core_db

        engines.append(core_db._get_engine())
    except Exception:
        pass
    try:
        from app.database import engine as app_engine

        engines.append(app_engine)
    except Exception:
        pass
    for eng in engines:
        try:
            sync = eng.sync_engine
            # `_dispatch` carries the existing pool's event listeners across.
            # Without it the asyncpg dialect's connect-time json/jsonb codec
            # registration is lost and every JSONB column read inside a
            # TestClient request comes back as a str ('{}' instead of {}),
            # which surfaces as a 500 in any route that reads one
            # (found 2026-09-17 via the delivery dashboard under test).
            sync.pool = NullPool(sync.pool._creator, dialect=sync.dialect,
                                 _dispatch=sync.pool.dispatch)
        except Exception:
            pass


try:
    _use_null_pool()
except Exception:  # pragma: no cover - never block the suite on this
    pass


def _database_reachable() -> bool:
    """Attempt a real connection, not just a TCP handshake.

    A TCP check is not sufficient here: a Postgres listening on the port with
    different credentials accepts the socket and then fails every query, which
    surfaces as a 500 and looks like an application bug rather than a missing
    test database. Authenticating is the only check that distinguishes them.
    """
    raw = os.environ.get("DATABASE_URL", "")
    parsed = urlparse(raw.replace("postgresql+asyncpg://", "postgresql://"))
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 5432
    try:
        with socket.create_connection((host, port), timeout=2):
            pass
    except Exception:
        return False
    try:
        import asyncio

        import asyncpg

        # urlparse does NOT percent-decode userinfo. A password containing any
        # URL-reserved character arrives here still encoded ("p+w" as "p%2Bw"),
        # authentication fails, DB_AVAILABLE goes False, and ~41 database-backed
        # tests skip with "No database reachable" against a database that is
        # perfectly reachable. The suite then reports green while covering less.
        #
        # SQLAlchemy decodes correctly, so the application works and only this
        # probe misreads the URL - which is what made it survive so long. Found
        # 2026-08-24 when the DEV runtime credential was rotated to one
        # containing '+' and '@'.
        user = unquote(parsed.username or "")
        password = unquote(parsed.password or "")
        database = unquote((parsed.path or "/").lstrip("/")) or "postgres"

        async def _probe():
            conn = await asyncio.wait_for(
                asyncpg.connect(
                    host=host, port=port,
                    user=user, password=password,
                    database=database,
                ),
                timeout=4,
            )
            await conn.close()
            return True

        return bool(asyncio.run(_probe()))
    except Exception:
        return False


DB_AVAILABLE = _database_reachable()


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """Clear the in-memory rate-limit windows before each test.

    The global limiter allows 10 requests per burst window per client IP, and
    every test shares the TestClient address. Without this, tests fail with 429
    in whatever order pytest happens to run them - a failure caused by the
    harness, not by the code, and one that moves around as tests are added.
    Resetting is preferable to disabling: the limiter middleware still executes,
    so its own behaviour stays covered.
    """
    try:
        from app.core import rate_limiter as rl

        rl._request_log.clear()
        rl._burst_log.clear()
    except Exception:
        pass
    # The login throttles are separate module-level buckets. Without clearing
    # them, the account-lockout and per-IP windows carry across tests - every
    # test shares one client address, so a later test sees a 429 earned by an
    # earlier one.
    try:
        from app.api import routes as api_routes

        api_routes._login_fail_by_account.clear()
        api_routes._login_attempts_by_ip.clear()
        api_routes._signup_by_ip.clear()
    except Exception:
        pass
    yield


# ─────────────────────────────────────────────────────────────────────────────
# Public sources are answered in-process, with SYNTHETIC data
#
# The connectors reach npiregistry.cms.hhs.gov, oig.hhs.gov and data.cms.gov
# over httpx. Tests that run the real pipeline used to call them live, which
# made results depend on those sources' data and availability on the day.
# `synthetic_public_sources.install` wraps httpx's network transport for the
# whole session, so application code runs unchanged and only the wire bytes are
# supplied here. Every response is invented; see tests/synthetic_public_sources.py.
#
# Session scope on purpose: module-scoped fixtures seed deliveries through the
# real pipeline, and they are set up before any function-scoped fixture.

@pytest.fixture(scope="session", autouse=True)
def _synthetic_public_sources_installed():
    """Install the synthetic answers for the three public sources, session-wide."""
    import synthetic_public_sources as sps

    patcher = pytest.MonkeyPatch()
    sps.install(patcher)
    try:
        yield sps.SOURCES
    finally:
        patcher.undo()


@pytest.fixture
def synthetic_public_sources(_synthetic_public_sources_installed):
    """The controller for the synthetic public sources, for a test that needs a
    particular answer (a found NPI, an excluded party, CMS rows, a fault).
    Defaults are restored, and the exclusion-list cache emptied, afterwards."""
    sources = _synthetic_public_sources_installed
    sources.reset()
    try:
        yield sources
    finally:
        sources.reset()
        sources.forget_leie_cache()


@pytest.fixture(scope="session")
def db_available() -> bool:
    return DB_AVAILABLE


@pytest.fixture
def db_required():
    """Skip a test that cannot run without a database."""
    if not DB_AVAILABLE:
        pytest.skip(
            "No database reachable at DATABASE_URL. This test exercises a "
            "database-backed path; skipping rather than reporting a false failure."
        )


@pytest.fixture
def client() -> TestClient:
    # No `with`: lifespan startup runs create_all() against the real database and
    # is not something a unit test should trigger.
    return TestClient(app, raise_server_exceptions=False)


#: The self-registered account the `auth_headers` fixture signs in as.
AUTH_FIXTURE_EMAIL = "test@test.local"
AUTH_FIXTURE_PASSWORD = "TestPassword123!"


@pytest.fixture
def auth_headers(client, db_required):
    """A bearer header for an ordinary, approved, self-registered account.

    Self-registration does not produce an account that can sign in: signup
    creates it pending (inactive, role `pending`), and it can sign in only
    after an administrator approves it. This fixture therefore follows the
    product's own path, over HTTP, and changes nothing in the application:

      1. `POST /api/auth/signup` (public) creates the pending account;
      2. `GET /api/admin/users/pending` and `POST /api/admin/users/{id}/approve`
         are called as an administrator, with an empty approval body, so the
         account receives the DEFAULT role and module grant an approval gives
         (tests using this fixture are about what a default account may do);
      3. `POST /api/auth/login` with the account's own password returns the
         token the tests use.

    The administrator is an active admin row inserted by the same helper the
    other database tests use (`support_delivery_api.headers_for`). The account
    persists in the test database, so later calls sign straight in.

    With a database present this fixture FAILS rather than returning nothing:
    an empty header would make every test using it skip or, worse, test the
    unauthenticated path while appearing to test authorization.
    """
    credentials = {"email": AUTH_FIXTURE_EMAIL, "password": AUTH_FIXTURE_PASSWORD}

    login = client.post("/api/auth/login", json=credentials)
    if login.status_code != 200:
        signup = client.post(
            "/api/auth/signup",
            json={**credentials, "full_name": "Test User", "company": "Test Corp"},
        )
        # 201: created pending. 400: already registered by an earlier test
        # (still pending if its approval did not complete).
        assert signup.status_code in (201, 400), (
            f"signup for the fixture account answered {signup.status_code}: {signup.text[:300]}")

        from support_delivery_api import headers_for

        admin = headers_for("admin")
        pending = client.get("/api/admin/users/pending", headers=admin)
        assert pending.status_code == 200, (
            f"the administrator's pending-user queue answered {pending.status_code}: "
            f"{pending.text[:300]}")
        mine = [u for u in pending.json() if u["email"] == AUTH_FIXTURE_EMAIL]
        assert len(mine) == 1, (
            f"the fixture account cannot sign in ({login.status_code}: {login.text[:200]}) "
            f"and is not in the pending queue; signup answered {signup.status_code}")
        approved = client.post(f"/api/admin/users/{mine[0]['id']}/approve", headers=admin, json={})
        assert approved.status_code == 200, (
            f"approval answered {approved.status_code}: {approved.text[:300]}")
        assert approved.json()["is_active"] is True and approved.json()["status"] == "active"

        login = client.post("/api/auth/login", json=credentials)
    assert login.status_code == 200, (
        f"the approved fixture account could not sign in: {login.status_code} {login.text[:300]}")
    token = login.json().get("access_token", "")
    assert token, "login answered 200 without an access token"
    return {"Authorization": f"Bearer {token}"}


# ─────────────────────────────────────────────────────────────────────────────
# Keeping API-boundary tests off the Internet
#
# `POST /api/v1/bulletin/run/{agency_id}` schedules the real collection cycle
# with `background_tasks.add_task(run_daily_cycle, ...)`, and Starlette's
# TestClient runs background tasks SYNCHRONOUSLY before returning the response.
# So a test asserting only "this route is guarded" executed a full live cycle
# against BlueSky, GDELT and C-SPAN. On a CI runner those hang, and the suite
# never reached a terminal state. Two separate test files hit it; reproduced
# identically on an earlier commit, which is how it was established as a harness
# defect rather than a product one.
#
# Both fixtures are OPT-IN. Made autouse for the whole suite they would be a far
# wider change than the defect warrants; a module asks for them with
# `pytestmark = pytest.mark.usefixtures("no_outbound_network")`.
# ─────────────────────────────────────────────────────────────────────────────

#: Addresses a test may legitimately open: the in-process TestClient transport
#: and a local database. Everything else is the Internet.
_LOCAL_ADDRESSES = {"127.0.0.1", "::1", "localhost", "0.0.0.0"}


@pytest.fixture
def no_outbound_network(monkeypatch):
    """Turn an escaped network call into a failure rather than a hang.

    `no_collection_cycle` is what keeps those modules deterministic; this is
    what proves it is still holding. Without it, a regression reintroduces a
    CI hang and nothing points at the cause.
    """
    real_connect = socket.socket.connect

    def guarded(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host not in _LOCAL_ADDRESSES:
            raise AssertionError(
                f"An API-boundary test attempted an outbound connection to "
                f"{host!r}. These tests must not depend on any third-party "
                f"service; mock at the narrowest boundary, or mark the test "
                f"`network` so the normal suite skips it.")
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture
def no_collection_cycle(monkeypatch):
    """Exercise the /run route without running a collection cycle.

    Patched where the ROUTE resolves it - `routes.run_daily_cycle`, bound at
    import - not in `engine`, so the substitution is exactly as wide as the one
    endpoint under test. The route, its guard, its agency lookup and its
    response all remain the real ones; only the work it schedules is replaced.

    Yields the list of calls, so a test can assert what the route asked for.
    """
    import app.bulletin_intelligence.routes as routes

    called = []

    async def _recorded(agency_id, auto_deliver=False, lookback_hours=72,
                        *args, **kwargs):
        called.append({"agency_id": agency_id, "auto_deliver": auto_deliver,
                       "lookback_hours": lookback_hours})
        return {"status": "mocked", "agency_id": agency_id}

    monkeypatch.setattr(routes, "run_daily_cycle", _recorded)
    return called


# Status codes that both mean "correctly gated". FastAPI 0.140 returns 401 for a
# missing credential where 0.115 returned 403; role refusal for an authenticated
# principal is still 403. Asserting on one alone breaks across that upgrade.
GATED = (401, 403)


@pytest.fixture(autouse=True, scope="module")
def _remove_seeded_delivery_rows():
    """After each module, delete rows the delivery-API seeding helper committed.

    tests/support_delivery_api.py seeds real jobs, intakes, records and issues
    so the HTTP layer can be exercised; those rows are committed and would
    otherwise be visible to later modules that assert on the whole estate
    (supervisor operations, legacy population counts). Modules that never
    imported the helper are unaffected.
    """
    yield
    helper = sys.modules.get("support_delivery_api") or sys.modules.get(
        "tests.support_delivery_api")
    if helper is not None and hasattr(helper, "cleanup"):
        try:
            helper.cleanup()
        except Exception as exc:  # noqa: BLE001 - never fail a module on cleanup
            print(f"support_delivery_api.cleanup failed: {type(exc).__name__}: {exc}")


@pytest.fixture(autouse=True)
def _reset_list_status_cache():
    """The delivery-list page caches two heavy per-intake counts for a short TTL
    (MQA-2026-010). A test that mutates evidence and then reads the list must
    never be answered from a previous test's entry."""
    try:
        from app.tefca_registry.rce import delivery_jobs as _jobs
        _jobs.reset_list_status_cache()
    except Exception:  # noqa: BLE001 - the module may be absent in a partial checkout
        pass
    yield


@pytest.fixture(autouse=True)
def _reset_sam_live_access_state():
    """SAM.gov live-access stops are per process (2026-11-26): a test that drives 429s or a run of not-routing
    answers must not leave later tests with live attempts stopped."""
    try:
        from app.Tefca import sam_screening as _sam
        _sam.reset_live_api_state()
    except Exception:  # noqa: BLE001
        pass
    yield

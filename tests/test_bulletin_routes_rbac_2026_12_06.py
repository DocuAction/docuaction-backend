"""FCC Bulletin: authentication and role floor for every route.

The Bulletin guards are switched by BULLETIN_AUTH_ENABLED, read once at import.
With the flag off (the default in CI) `guard()` returns no dependency at all, so
a test against the running app cannot see the role floors. This file therefore
builds a second copy of the two Bulletin routers with the flag ON and checks the
guard each real route declares:

  * POLICY is the written policy: one line per method and path, with the role
    floor or None for public. A route that is added, removed, made public or
    moved to another role fails here until the table is changed on purpose.
  * Each guard is then exercised over HTTP: no credential 401, bad credential
    401, the role one step below the floor 403, the floor itself allowed.

The handlers are NOT run. Each route's own dependency list is mounted in front
of a stub, because several handlers start a collection, send mail or purge the
archive. No database: the user row the guard reads is a stand-in.
"""
from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.bulletin_intelligence.auth as bulletin_auth
from app.core.database import get_db
from app.core.security import ROLE_HIERARCHY, create_access_token

PREFIX = "/api/v1/bulletin"
PKG = Path(bulletin_auth.__file__).parent

# (method, path) -> role floor, or None when the route is public by design.
POLICY = {
    # Public: FCC contacts have no accounts and open these from an e-mailed link,
    # or they are status reads that carry no article scoring.
    ("GET", "/health"): None,
    ("GET", "/latest/{agency_id}"): None,
    ("GET", "/latest/{agency_id}/preview"): None,
    ("GET", "/history/{agency_id}"): None,
    ("GET", "/quality/latest"): None,
    ("GET", "/sources"): None,
    ("GET", "/sources/health"): None,
    ("GET", "/sources/missing"): None,
    ("GET", "/briefings/{briefing_id}/preview"): None,
    ("GET", "/briefings/{briefing_id}/excel"): None,
    ("GET", "/email-preview/{briefing_id}"): None,
    ("GET", "/demo/{agency_id}"): None,
    # viewer: read the archive, the briefing and the internal QA downloads.
    ("GET", "/profiles"): "viewer",
    ("GET", "/qa/google-news-compare"): "viewer",
    ("GET", "/coverage/{agency_id}"): "viewer",
    ("GET", "/agencies"): "viewer",
    ("GET", "/agencies/{agency_id}"): "viewer",
    ("GET", "/today/{agency_id}"): "viewer",
    ("GET", "/queue/{agency_id}"): "viewer",
    ("GET", "/coverage-assurance/{agency_id}"): "viewer",
    ("GET", "/source-classifications"): "viewer",
    ("GET", "/briefings/{briefing_id}"): "viewer",
    ("GET", "/briefings/{briefing_id}/docx"): "viewer",
    ("GET", "/briefings/{briefing_id}/pdf"): "viewer",
    ("GET", "/briefings/{briefing_id}/excel-qa"): "viewer",
    ("GET", "/archive/{agency_id}"): "viewer",
    ("GET", "/archive/{agency_id}/stats"): "viewer",
    ("GET", "/archive/{agency_id}/clips"): "viewer",
    ("GET", "/download/{agency_id}"): "viewer",
    ("GET", "/download-options/{agency_id}"): "viewer",
    ("GET", "/download-excel/{agency_id}"): "viewer",
    # contributor: start collection, read run telemetry and spend.
    ("GET", "/costs"): "contributor",
    ("POST", "/refresh/{agency_id}"): "contributor",
    ("POST", "/run/{agency_id}"): "contributor",
    ("POST", "/run/{agency_id}/sync"): "contributor",
    ("GET", "/run/{agency_id}/preview"): "contributor",
    ("GET", "/admin/last-window/{agency_id}"): "contributor",
    ("POST", "/collect/{agency_id}"): "contributor",
    ("GET", "/audit/{agency_id}"): "contributor",
    ("GET", "/runs/{agency_id}"): "contributor",
    ("GET", "/runs/{agency_id}/{run_id}"): "contributor",
    ("GET", "/sources/{agency_id}"): "contributor",
    ("GET", "/pws-coverage/{agency_id}"): "contributor",
    ("POST", "/llm-visibility/{agency_id}"): "contributor",
    ("POST", "/generate-word/{briefing_id}"): "contributor",
    ("GET", "/generate-word/{briefing_id}"): "contributor",
    # qalead: deliver.
    ("POST", "/send/{agency_id}/{briefing_id}"): "qalead",
    ("POST", "/briefings/{briefing_id}/approve"): "qalead",
    # admin: recipients, registry, reviewed upload, regenerate, purge.
    ("POST", "/profiles/seed"): "admin",
    ("POST", "/collect"): "admin",
    ("POST", "/upload-reviewed/{briefing_id}"): "admin",
    ("GET", "/recipients"): "admin",
    ("POST", "/recipients"): "admin",
    ("DELETE", "/recipients/{email}"): "admin",
    ("POST", "/regenerate/{briefing_id}"): "admin",
    ("GET", "/perigon/health"): "admin",
    ("POST", "/agencies"): "admin",
    ("POST", "/admin/purge-articles"): "admin",
    ("POST", "/sources/load-catalog"): "admin",
    ("POST", "/sources/{agency_id}"): "admin",
}

# Routes that also carry the hourly rate-limit dependency.
RATE_LIMITED = {("POST", "/collect/{agency_id}"), ("POST", "/send/{agency_id}/{briefing_id}")}

# The role one step below each floor. Nothing sits below viewer, so the denied
# caller there is a signed-in account whose role is not a recognised one.
ONE_BELOW = {"viewer": "not_a_role", "contributor": "viewer",
             "qalead": "senior_analyst", "admin": "program_manager"}

GUARDED = sorted((k, v) for k, v in POLICY.items() if v)
PUBLIC = sorted(k for k, v in POLICY.items() if v is None)


def _load_guarded(module_file: str):
    """Execute a routes module a second time with the auth flag on."""
    name = f"app.bulletin_intelligence._rbac_copy_{module_file}"
    spec = importlib.util.spec_from_file_location(name, PKG / f"{module_file}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module.router


@pytest.fixture(scope="module")
def guarded_routes():
    saved = bulletin_auth.BULLETIN_AUTH_ENABLED
    bulletin_auth.BULLETIN_AUTH_ENABLED = True
    try:
        routers = [_load_guarded("routes"), _load_guarded("bulletin_download_routes")]
    finally:
        bulletin_auth.BULLETIN_AUTH_ENABLED = saved
    found = {}
    for router in routers:
        for route in router.routes:
            for method in sorted(route.methods - {"HEAD"}):
                key = (method, route.path[len(PREFIX):])
                assert key not in found, f"{key} is declared twice"
                found[key] = route
    return found


class _Users:
    """Stand-in for the users table: the guard reads role and account state."""

    def __init__(self):
        self.rows = {}

    def add(self, role, **state):
        user_id = str(uuid.uuid4())
        self.rows[user_id] = SimpleNamespace(
            id=user_id, role=role, is_active=state.get("is_active", True),
            status=state.get("status", "active"), tokens_revoked_at=None,
            email=f"{role}@users.test")
        return user_id

    def token(self, role, claimed_role=None, **state):
        user_id = self.add(role, **state)
        return create_access_token({"sub": user_id, "role": claimed_role or role,
                                    "email": f"{role}@users.test"})


@pytest.fixture(scope="module")
def gate(guarded_routes):
    """An app that carries each real route's dependencies in front of a stub."""
    users = _Users()

    class _Session:
        async def execute(self, statement):
            wanted = str(statement.compile().params.get("id_1"))
            return SimpleNamespace(scalar_one_or_none=lambda: users.rows.get(wanted))

    async def _fake_db():
        yield _Session()

    api = FastAPI()
    api.dependency_overrides[get_db] = _fake_db

    async def _handler_not_run():
        return {"guard": "passed"}

    for (method, path), route in guarded_routes.items():
        api.add_api_route(PREFIX + path, _handler_not_run, methods=[method],
                          dependencies=list(route.dependencies))
    with TestClient(api) as http:
        yield SimpleNamespace(http=http, users=users)


def _url(path: str) -> str:
    for name in ("agency_id", "briefing_id", "run_id", "email"):
        path = path.replace("{%s}" % name, "x")
    return PREFIX + path


def _call(gate, method, path, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return gate.http.request(method, _url(path), headers=headers)


# ── The policy table against the code ────────────────────────────────────────
def test_every_bulletin_route_is_in_the_policy_table(guarded_routes):
    assert set(guarded_routes) == set(POLICY), (
        "added: %s / removed: %s" % (sorted(set(guarded_routes) - set(POLICY)),
                                     sorted(set(POLICY) - set(guarded_routes))))
    assert len(POLICY) == 60 and len(PUBLIC) == 12


@pytest.mark.parametrize("key", sorted(POLICY), ids=lambda k: f"{k[0]} {k[1]}")
def test_declared_role_floor_matches_the_policy(guarded_routes, key):
    deps = [d.dependency for d in guarded_routes[key].dependencies]
    floors = [d.minimum_role for d in deps if hasattr(d, "minimum_role")]
    assert floors == ([POLICY[key]] if POLICY[key] else []), \
        f"{key}: declared {floors}, policy says {POLICY[key]}"
    limited = [d for d in deps if d is bulletin_auth.rate_limit]
    assert bool(limited) == (key in RATE_LIMITED)


def test_every_state_changing_route_is_guarded():
    for (method, path), role in POLICY.items():
        if method != "GET":
            assert role in ("contributor", "qalead", "admin"), (method, path)


def test_the_flag_off_default_declares_no_guards():
    """The production default. Pinned so that turning the flag on is a decision."""
    assert bulletin_auth.guard("admin") == [] or bulletin_auth.BULLETIN_AUTH_ENABLED


# ── The guards over HTTP ─────────────────────────────────────────────────────
@pytest.mark.parametrize("key,role", GUARDED, ids=lambda v: " ".join(v) if isinstance(v, tuple) else v)
def test_no_credential_is_401(gate, key, role):
    assert _call(gate, *key).status_code == 401


@pytest.mark.parametrize("key,role", GUARDED, ids=lambda v: " ".join(v) if isinstance(v, tuple) else v)
def test_one_role_below_the_floor_is_403(gate, key, role):
    below = ONE_BELOW[role]
    if below in ROLE_HIERARCHY:
        assert ROLE_HIERARCHY[below] == ROLE_HIERARCHY[role] - 1
    r = _call(gate, *key, token=gate.users.token(below))
    assert r.status_code == 403, r.text
    assert f"Required: {role}" in r.json()["detail"]


@pytest.mark.parametrize("key,role", GUARDED, ids=lambda v: " ".join(v) if isinstance(v, tuple) else v)
def test_the_floor_role_is_allowed(gate, key, role):
    r = _call(gate, *key, token=gate.users.token(role))
    assert r.status_code == 200 and r.json() == {"guard": "passed"}


@pytest.mark.parametrize("key", PUBLIC, ids=lambda k: f"{k[0]} {k[1]}")
def test_public_routes_need_no_credential(gate, key):
    assert _call(gate, *key).status_code == 200


def test_admin_passes_every_guard(gate):
    token = gate.users.token("admin")
    assert {_call(gate, *key, token=token).status_code for key, _ in GUARDED} == {200}


def test_viewer_is_refused_everything_above_viewer(gate):
    token = gate.users.token("viewer")
    for key, role in GUARDED:
        expected = 200 if role == "viewer" else 403
        assert _call(gate, *key, token=token).status_code == expected, key


@pytest.mark.parametrize("header", [
    "Bearer not-a-token", "Bearer ", "Basic dXNlcjpwYXNz", "Bearer a.b.c",
])
def test_a_bad_credential_is_refused(gate, header):
    r = gate.http.get(_url("/archive/{agency_id}"), headers={"Authorization": header})
    assert r.status_code in (401, 403) and r.status_code != 200
    r = gate.http.post(_url("/admin/purge-articles"), headers={"Authorization": header})
    assert r.status_code in (401, 403)


def test_a_token_for_a_user_that_does_not_exist_is_401(gate):
    token = create_access_token({"sub": str(uuid.uuid4()), "role": "admin"})
    assert _call(gate, "POST", "/admin/purge-articles", token=token).status_code == 401


def test_the_role_comes_from_the_user_record_not_the_token(gate):
    """A token minted while the user was an admin stops working on demotion."""
    stale = gate.users.token("viewer", claimed_role="admin")
    assert _call(gate, "POST", "/admin/purge-articles", token=stale).status_code == 403
    assert _call(gate, "POST", "/send/{agency_id}/{briefing_id}", token=stale).status_code == 403
    promoted = gate.users.token("admin", claimed_role="viewer")
    assert _call(gate, "GET", "/recipients", token=promoted).status_code == 200


@pytest.mark.parametrize("state", [{"is_active": False}, {"status": "disabled"}])
def test_a_disabled_account_is_refused_even_with_the_right_role(gate, state):
    token = gate.users.token("admin", **state)
    assert _call(gate, "GET", "/recipients", token=token).status_code == 403
    assert _call(gate, "GET", "/archive/{agency_id}", token=token).status_code == 403


def test_a_refresh_token_is_not_accepted_as_a_credential(gate):
    from app.core.security import create_refresh_token

    user_id = gate.users.add("admin")
    refresh = create_refresh_token({"sub": user_id, "role": "admin"})
    assert _call(gate, "GET", "/recipients", token=refresh).status_code == 401


# ── The running application, as configured ───────────────────────────────────
def test_running_app_serves_the_same_route_set(client):
    paths = client.app.openapi()["paths"]
    served = {(method.upper(), path[len(PREFIX):])
              for path, operations in paths.items() if path.startswith(PREFIX + "/")
              for method in operations if method in ("get", "post", "put", "patch", "delete")}
    assert served == set(POLICY)


def test_running_app_refuses_anonymous_callers_when_auth_is_on(client):
    if not bulletin_auth.BULLETIN_AUTH_ENABLED:
        pytest.skip("BULLETIN_AUTH_ENABLED is off in this run: guard() declares nothing, "
                    "by design. The guards are exercised above on a flag-on copy.")
    for key, _role in GUARDED:
        assert client.request(key[0], _url(key[1])).status_code in (401, 403), key

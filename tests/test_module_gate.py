"""Server-side module boundary (app/core/modules.py).

A federal TEFCA deployment must not serve GovCon endpoints, and hiding a link is
not a boundary. These tests prove the gate answers 404 before routing for a
disabled module, serves Core and TEFCA paths unchanged, keeps the default
profile identical to pre-gate behaviour, and fails closed on a bad profile name.
"""
import os

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.core import modules
from app.core.modules import (MODULE_REGISTRY, PROGRAM_PROFILES, ModuleGateMiddleware,
                              deployment_profile, module_enabled, module_for_path,
                              profile_summary, reset_profile_cache)


@pytest.fixture
def profile(monkeypatch):
    """Set the deployment environment for one test and clear the cached profile."""
    def _set(program=None, disabled=None, enabled=None):
        for k in ("DOCUACTION_PROGRAM", "DOCUACTION_MODULES_DISABLED", "DOCUACTION_MODULES_ENABLED"):
            monkeypatch.delenv(k, raising=False)
        if program is not None:
            monkeypatch.setenv("DOCUACTION_PROGRAM", program)
        if disabled is not None:
            monkeypatch.setenv("DOCUACTION_MODULES_DISABLED", disabled)
        if enabled is not None:
            monkeypatch.setenv("DOCUACTION_MODULES_ENABLED", enabled)
        reset_profile_cache()
    yield _set
    reset_profile_cache()


def _app():
    async def ok(request):
        return JSONResponse({"path": request.url.path})
    app = Starlette(routes=[
        Route("/api/ats/jobs", ok), Route("/ats/jobs", ok), Route("/api/rfq/1/bom", ok),
        Route("/api/healthcare/metrics", ok), Route("/api/v1/bulletin/latest", ok),
        Route("/api/tefca/status", ok), Route("/api/reports/sow", ok), Route("/api/learning/TEFCA_ARC", ok),
        Route("/api/auth/me", ok), Route("/api/admin/users", ok), Route("/api/documents", ok), Route("/health", ok),
    ])
    app.add_middleware(ModuleGateMiddleware)
    return TestClient(app)


# ── path -> module mapping ────────────────────────────────────────────────────

def test_registry_maps_govcon_paths_with_and_without_api_prefix():
    assert module_for_path("/api/ats/jobs") == "govcon"
    assert module_for_path("/ats/jobs") == "govcon"
    assert module_for_path("/api/rfq/1/bom") == "govcon"
    assert module_for_path("/api/deal-registrations") == "govcon"


def test_registry_maps_tefca_and_optional_core_modules():
    assert module_for_path("/api/tefca/arc/cases") == "tefca_arc"
    assert module_for_path("/api/reports/sow") == "tefca_arc"
    assert module_for_path("/api/learning/TEFCA_ARC") == "tefca_arc"
    assert module_for_path("/api/healthcare/metrics") == "healthcare_claims"
    assert module_for_path("/api/v1/case-management/patients") == "case_management"
    assert module_for_path("/api/migration/status") == "migration_intelligence"


def test_core_paths_map_to_no_module_and_are_always_enabled():
    for path in ("/api/auth/me", "/api/admin/users", "/api/documents", "/api/config", "/health", "/api/enterprise/audit"):
        assert module_for_path(path) is None, path
        assert module_enabled(module_for_path(path))


def test_prefix_match_is_segment_bounded():
    assert module_for_path("/api/atsx/jobs") is None
    assert module_for_path("/api/tefcaX") is None


# ── profiles ─────────────────────────────────────────────────────────────────

def test_default_profile_is_all_modules_enabled(profile):
    profile()
    program, enabled = deployment_profile()
    assert program == "ALL"
    assert enabled == frozenset(MODULE_REGISTRY)
    assert profile_summary()["disabled_modules"] == []


def test_tefca_profile_enables_only_tefca_module(profile):
    profile("TEFCA_ARC")
    program, enabled = deployment_profile()
    assert program == "TEFCA_ARC"
    assert enabled == frozenset({"tefca_arc", "platform_operations"})
    assert "govcon" in profile_summary()["disabled_modules"]


def test_unknown_profile_fails_closed_to_tefca(profile):
    profile("PRODUCTION-EVERYTHING")
    program, enabled = deployment_profile()
    assert program == "TEFCA_ARC"
    assert enabled == frozenset({"tefca_arc", "platform_operations"})


def test_profile_name_is_case_and_dash_insensitive(profile):
    profile("tefca-arc")
    assert deployment_profile()[0] == "TEFCA_ARC"


def test_disabled_override_removes_module_from_default_profile(profile):
    profile("ALL", disabled="govcon,healthcare_claims")
    _p, enabled = deployment_profile()
    assert "govcon" not in enabled and "healthcare_claims" not in enabled and "tefca_arc" in enabled


def test_enabled_override_reenables_known_module_only(profile):
    profile("TEFCA_ARC", enabled="bulletin_intelligence,not_a_module")
    _p, enabled = deployment_profile()
    assert enabled == frozenset({"tefca_arc", "platform_operations", "bulletin_intelligence"})


def test_profile_summary_is_module_ids_only(profile):
    profile("TEFCA_ARC")
    summary = profile_summary()
    assert set(summary) == {"program", "enabled_modules", "disabled_modules"}
    for value in summary["enabled_modules"] + summary["disabled_modules"]:
        assert value in MODULE_REGISTRY


# ── the gate itself ───────────────────────────────────────────────────────────

def test_gate_is_transparent_under_default_profile(profile):
    profile()
    client = _app()
    for path in ("/api/ats/jobs", "/ats/jobs", "/api/healthcare/metrics", "/api/tefca/status", "/api/auth/me", "/health"):
        assert client.get(path).status_code == 200, path


def test_gate_answers_404_for_disabled_module_before_routing(profile):
    profile("TEFCA_ARC")
    client = _app()
    for path in ("/api/ats/jobs", "/ats/jobs", "/api/rfq/1/bom", "/api/healthcare/metrics", "/api/v1/bulletin/latest"):
        r = client.get(path)
        assert r.status_code == 404, path
        body = r.json()
        assert body["code"] == "NOT_FOUND" and body["error"] == "Not Found" and "request_id" in body


def test_gate_404_is_indistinguishable_from_unmounted_route(profile):
    profile("TEFCA_ARC")
    client = _app()
    gated = client.get("/api/ats/jobs").json()
    assert set(gated) == {"error", "code", "request_id"}
    # No module name, profile name or hint leaks in the body.
    assert "govcon" not in str(gated).lower() and "tefca" not in str(gated).lower()


def test_gate_serves_tefca_and_core_under_tefca_profile(profile):
    profile("TEFCA_ARC")
    client = _app()
    for path in ("/api/tefca/status", "/api/reports/sow", "/api/learning/TEFCA_ARC", "/api/auth/me", "/api/admin/users", "/api/documents", "/health"):
        assert client.get(path).status_code == 200, path


def test_gate_applies_to_every_method(profile):
    profile("TEFCA_ARC")
    client = _app()
    for method in ("get", "post", "put", "delete", "patch"):
        assert getattr(client, method)("/api/ats/jobs").status_code == 404, method


def test_gate_is_wired_into_the_application():
    """The real app mounts the gate (inside CORS, so a gated 404 carries CORS headers)."""
    from app.main import app
    names = [m.cls.__name__ for m in app.user_middleware]
    assert "ModuleGateMiddleware" in names
    # Starlette inserts each add_middleware() at the FRONT of user_middleware, so
    # the list reads outermost first: TrustedHost, CORS, RateLimit, ModuleGate.
    assert names.index("TrustedHostMiddleware") < names.index("CORSMiddleware") < names.index("RateLimitMiddleware") < names.index("ModuleGateMiddleware")


def test_every_govcon_router_prefix_is_covered_by_the_registry():
    """If someone ever mounts app/routers, the gate already owns those prefixes
    (as declared, i.e. without "/api"). "/api/export" and "/api/intel" are Core."""
    import glob, re
    prefixes = set()
    for f in glob.glob(os.path.join(os.path.dirname(__file__), "..", "app", "routers", "*.py")):
        m = re.search(r'prefix="(/[a-z-]+)', open(f, encoding="utf-8").read())
        if m:
            prefixes.add(m.group(1))
    assert prefixes, "no GovCon routers found — inventory changed"
    uncovered = {p for p in prefixes if module_for_path(p) != "govcon"}
    assert not uncovered, uncovered
    # Core document export and meeting intelligence keep their /api paths.
    assert module_for_path("/api/export/abc/pdf") is None
    assert module_for_path("/api/intel/dashboard") == "meeting_intelligence"


# ── TEFCA_ARC_BULLETIN (allowlist profile) ───────────────────────────────────

_REFUSED = (
    "/api/ats/jobs", "/ats/jobs", "/export", "/intel", "/api/export/abc/pdf", "/api/intel/dashboard",
    "/api/migration/status", "/api/meetings/process", "/api/transcribe", "/api/automations",
    "/api/compare-documents", "/api/extract-structured", "/api/document-memory",
    "/api/healthcare/metrics", "/api/v1/case-management/patients",
    "/api/enterprise/actions", "/api/enterprise/queue/process", "/api/enterprise/jobs/create",
    "/api/enterprise/decisions/1", "/api/decisions/defensibility", "/api/validation/queue",
    "/api/documents", "/api/documents/upload", "/api/outputs/1", "/api/process-file",
    "/api/intelligence/outputs", "/api/templates", "/api/plan/usage", "/api/sla/check",
    "/api/sla/notifications", "/api/enterprise", "/api/something-new",
    "/api/enterprise/audit", "/api/enterprise/audit/entity/1", "/api/enterprise/tenant",
    "/api/enterprise/tenant/setup", "/api/enterprise/status",
)
_SERVED = (
    "/health", "/api/config", "/api/auth/me", "/api/auth/login", "/api/auth/refresh",
    "/api/admin/users", "/api/admin/users/1/activity", "/api/tefca/audit-trail", "/api/process",
    "/api/tefca/status", "/api/tefca/validation/queue", "/api/tefca/arc/cases",
    "/api/v1/tefca/reviews", "/api/v1/usps/metrics", "/api/reports/sow",
    "/api/learning/TEFCA_ARC", "/api/v1/bulletin/latest",
)


def _scope_client():
    async def ok(request):
        return JSONResponse({"path": request.url.path})
    app = Starlette(routes=[Route(p, ok, methods=["GET", "POST"]) for p in _REFUSED + _SERVED])
    app.add_middleware(ModuleGateMiddleware)
    return TestClient(app)


def test_scoped_profile_enables_the_two_products_only(profile):
    profile("TEFCA_ARC_BULLETIN")
    assert deployment_profile() == ("TEFCA_ARC_BULLETIN", frozenset({"tefca_arc", "bulletin_intelligence"}))


def test_scoped_profile_refuses_everything_not_named(profile):
    profile("TEFCA_ARC_BULLETIN")
    client = _scope_client()
    for path in _REFUSED:
        assert client.get(path).status_code == 404, path
        assert client.post(path).status_code == 404, path


def test_scoped_profile_serves_the_products_and_named_core(profile):
    profile("TEFCA_ARC_BULLETIN")
    client = _scope_client()
    for path in _SERVED:
        assert client.get(path).status_code == 200, path


def test_default_profile_serves_all_of_them(profile):
    profile()
    client = _scope_client()
    for path in _REFUSED + _SERVED:
        assert client.get(path).status_code == 200, path


@pytest.mark.parametrize("path", [
    "/api/documents/", "/API/DOCUMENTS", "/Api/Documents", "/api/Documents",
    "/api/%64ocuments", "/api%2Fdocuments", "/%61pi/documents", "//api/documents",
    "/api/documents%23", "/api/documents%3F", "/api/admin%23/../documents",
    "/api/admin%2F..%2Fdocuments", "/api/validation/queue/", "/api/auth/../documents",
])
def test_path_variants_never_reach_a_refused_route(profile, path):
    profile("TEFCA_ARC_BULLETIN")
    reached = []

    async def hit(request):
        reached.append(request.scope["path"])
        return JSONResponse({})
    app = Starlette(routes=[Route("/api/documents", hit), Route("/api/validation/queue", hit)])
    app.add_middleware(ModuleGateMiddleware)
    response = TestClient(app).get(path)
    assert reached == [], (path, response.status_code)


@pytest.mark.parametrize("scope, served", [
    ({"path": "/api/documents"}, False),
    ({"path": "/base/api/documents", "root_path": "/base"}, False),
    ({"path": "/base/api/tefca/status", "root_path": "/base"}, True),
    ({"path": "/api/tefca/status", "root_path": "/api"}, False),
])
def test_gate_decides_on_the_router_path(profile, scope, served):
    profile("TEFCA_ARC_BULLETIN")
    assert modules.path_served(modules._route_path(scope)) is served


def test_gate_does_not_depend_on_the_host_header(profile):
    profile("TEFCA_ARC_BULLETIN")
    client = _scope_client()
    response = client.get("/api/documents", headers={"host": "testserver/health?"})
    assert response.status_code == 404


def test_every_mounted_route_has_a_recorded_scope_decision():
    """A new router must be owned by a module or named in one of the two Core lists."""
    from fastapi.routing import iter_route_contexts

    from app.main import app
    paths = sorted({c.path for c in iter_route_contexts(app.routes) if c.path})
    assert len(paths) > 200, "route inventory looks incomplete: %d" % len(paths)
    undecided = [p for p in paths if module_for_path(p) is None
                 and not modules.matches_prefix(p, modules.SCOPED_CORE_PREFIXES)
                 and not modules.matches_prefix(p, modules.SCOPED_REFUSED_CORE_PREFIXES)]
    assert not undecided, undecided


def test_core_lists_do_not_overlap():
    for path in modules.SCOPED_CORE_PREFIXES:
        assert module_for_path(path) is None, path
        assert not modules.matches_prefix(path, modules.SCOPED_REFUSED_CORE_PREFIXES), path


def test_release_probe_covers_every_refused_module_and_core_prefix():
    text = open(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows", "deploy-backend.yml"),
                encoding="utf-8").read()
    probes = text.split('not_served = """')[1].split('""".split()')[0].split()
    refused = set(MODULE_REGISTRY) - PROGRAM_PROFILES["TEFCA_ARC_BULLETIN"]
    assert refused == {module_for_path(p) for p in probes} - {None}
    for prefix in modules.SCOPED_REFUSED_CORE_PREFIXES:
        if prefix.startswith("/api/"):
            assert any(modules.matches_prefix(p, (prefix,)) for p in probes), prefix


@pytest.mark.parametrize("program", ["ALL", "TEFCA_ARC_BULLETIN"])
def test_bulletin_scheduler_gate_is_on(profile, program):
    """app/main.py starts the Bulletin store and scheduler only if this is true."""
    profile(program)
    assert module_enabled("bulletin_intelligence")


def test_enabled_override_cannot_widen_the_allowlist_profile(profile):
    profile(program="TEFCA_ARC_BULLETIN",
            enabled="meeting_intelligence,platform_operations,bulletin_intelligence")
    program, enabled = modules.deployment_profile()
    assert program == "TEFCA_ARC_BULLETIN"
    assert enabled == frozenset({"tefca_arc", "bulletin_intelligence"})
    assert not modules.path_served("/api/meetings")

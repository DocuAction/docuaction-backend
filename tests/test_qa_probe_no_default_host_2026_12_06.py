"""The QA readiness self-probe has no default host (Directive v3.3.4 item 5).

Before 2026-12-06 `PlatformReadinessCheck.check_api_endpoints` fell back to the
Production API when neither QA_BASE_URL nor API_PUBLIC_URL was set, so a CI test
job reached Production (recorded in Backend Tests run 47615120308). These tests
pin the corrected behaviour:

* unset -> NO HTTP client is built and NO name is resolved; the check is listed
  under "not_run" and does not count toward checks / score / ready;
* set to an explicit loopback value -> exactly that value is requested.

No database and no network: the HTTP client and socket resolution are stubbed so
that any attempt fails the test.
"""
from __future__ import annotations

import socket

import pytest

from app.Tefca import qa_engine

_VARS = ("QA_BASE_URL", "API_PUBLIC_URL")


def _forbid_all_network(monkeypatch):
    """Any HTTP client construction, name resolution or connect fails the test."""
    import httpx

    attempts = []

    class _NoClient:
        def __init__(self, *a, **k):
            attempts.append(("httpx.AsyncClient", a, k))
            raise AssertionError("an HTTP client was built although no probe target is configured")

    def _no_resolve(host, *a, **k):
        attempts.append(("getaddrinfo", host))
        raise AssertionError(f"name resolution attempted for {host!r}")

    def _no_connect(self, address, *a, **k):
        attempts.append(("connect", address))
        raise AssertionError(f"connect attempted to {address!r}")

    monkeypatch.setattr(httpx, "AsyncClient", _NoClient)
    monkeypatch.setattr(socket, "getaddrinfo", _no_resolve)
    monkeypatch.setattr(socket.socket, "connect", _no_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _no_connect)
    return attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("values", [
    {},                                              # both absent
    {"QA_BASE_URL": "", "API_PUBLIC_URL": ""},       # both empty
    {"QA_BASE_URL": "   ", "API_PUBLIC_URL": " "},   # whitespace only
])
async def test_unconfigured_probe_makes_no_request_and_resolves_no_name(monkeypatch, values):
    for v in _VARS:
        monkeypatch.delenv(v, raising=False)
    for k, val in values.items():
        monkeypatch.setenv(k, val)
    attempts = _forbid_all_network(monkeypatch)

    out = await qa_engine.PlatformReadinessCheck().check_api_endpoints()

    assert attempts == []
    assert out["name"] == "api_endpoints"
    assert out["not_run"] is True
    assert out["passed"] is None            # neither passed nor failed: nothing was observed
    assert "not configured" in out["detail"] and "no request made" in out["detail"]
    assert "docuaction" not in out["detail"].lower()


@pytest.mark.asyncio
async def test_unconfigured_probe_is_listed_as_not_run_and_does_not_lower_the_score(monkeypatch):
    for v in _VARS:
        monkeypatch.delenv(v, raising=False)
    attempts = _forbid_all_network(monkeypatch)

    result = await qa_engine.PlatformReadinessCheck().run(db=None)
    without_http = await qa_engine.PlatformReadinessCheck().run(db=None, skip_http=True)

    assert attempts == []
    names = [c["name"] for c in result["checks"]]
    assert "api_endpoints" not in names
    assert [n["name"] for n in result["not_run"]] == ["api_endpoints"]
    assert all(isinstance(c["passed"], bool) for c in result["checks"])
    # The unconfigured probe changes nothing about what was actually checked.
    assert names == [c["name"] for c in without_http["checks"]]
    assert result["score"] == without_http["score"]
    assert result["ready"] == without_http["ready"]
    assert without_http["not_run"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("env,expected_base", [
    ({"QA_BASE_URL": "http://127.0.0.1:8103"}, "http://127.0.0.1:8103"),
    ({"QA_BASE_URL": "http://127.0.0.1:8103/"}, "http://127.0.0.1:8103"),
    ({"API_PUBLIC_URL": "http://127.0.0.1:8104"}, "http://127.0.0.1:8104"),
    # QA_BASE_URL wins when both are set.
    ({"QA_BASE_URL": "http://127.0.0.1:8103", "API_PUBLIC_URL": "http://127.0.0.1:8104"},
     "http://127.0.0.1:8103"),
])
async def test_explicit_loopback_value_is_the_only_target(monkeypatch, env, expected_base):
    import httpx

    for v in _VARS:
        monkeypatch.delenv(v, raising=False)
    for k, val in env.items():
        monkeypatch.setenv(k, val)
    seen = []

    class _Resp:
        status_code = 200

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            seen.append(url)
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    out = await qa_engine.PlatformReadinessCheck().check_api_endpoints()

    assert seen == [expected_base + "/health", expected_base + "/api/tefca/status"]
    assert out["passed"] is True and not out.get("not_run")


def test_no_project_host_literal_remains_in_the_probe():
    import inspect

    src = inspect.getsource(qa_engine.PlatformReadinessCheck.check_api_endpoints)
    for needle in ("docuaction.io", "azurewebsites.net", "azurecontainerapps.io", "https://"):
        assert needle not in src, needle

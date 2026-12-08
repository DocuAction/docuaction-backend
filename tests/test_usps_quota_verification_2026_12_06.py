"""USPS shared quota: engineering verification, no database (2026-12-06).

The overall per-check deadline (review finding S-10), flag-off compatibility
(no database access at all), what reaches the logs, a malformed Retry-After,
and the window edge. Database-backed verification is in
test_usps_shared_quota_db_2026_12_05.py.

Every USPS response is CONTROLLED (httpx.MockTransport). No test calls USPS.
"""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from app.tefca_registry import usps_client as uc
from app.tefca_registry import usps_quota as uq
from app.tefca_registry.usps_client import USPSClient
from app.tefca_registry.usps_quota import PostgresQuotaLimiter, QuotaLimiter

SECRET = "client-secret-do-not-log-xyz789"
CLIENT_ID = "consumer-key-do-not-echo-123"
BEARER = "bearer-token-do-not-log-555"
DSN = "postgresql+asyncpg://dbuser:dbpassword-do-not-log@db.internal.example:5432/prod"
STREET = "742 Evergreen Terrace"
ADDRESS_OK = {"address": {"streetAddress": "742 EVERGREEN TER", "city": "SPRINGFIELD",
                          "state": "VA", "ZIPCode": "22150", "ZIPPlus4": "1234"},
              "additionalInfo": {"DPVConfirmation": "Y"}}


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def _token():
    return httpx.Response(200, json={"access_token": BEARER, "expires_in": 3600})


def _client(handler, **kw) -> USPSClient:
    kw.setdefault("environment", "production")
    kw.setdefault("wallclock", lambda: 1_800_000_000.0)
    client = USPSClient(client_id=CLIENT_ID, client_secret=SECRET,
                        transport=httpx.MockTransport(handler), **kw)
    client.slept = []

    async def _sleep(seconds):
        client.slept.append(seconds)
        clock = kw.get("clock")
        if hasattr(clock, "advance"):
            clock.advance(seconds)                     # time passes while "asleep"

    client._sleep = _sleep
    return client


async def _check(client):
    return await client.standardize(STREET, city="Springfield", state="VA")


# == S-10: one deadline for the whole check =========================================================

def test_the_default_deadline_is_twenty_seconds(monkeypatch):
    monkeypatch.delenv("USPS_CHECK_DEADLINE_S", raising=False)
    assert _client(lambda r: _token()).check_deadline_s == uc.CHECK_DEADLINE_S == 20.0


@pytest.mark.parametrize("value,expected", [
    ("5", 5.0), ("0.2", 1.0), ("999", 120.0),               # kept between 1 s and 120 s
    ("0", 20.0), ("-3", 20.0), ("nan", 20.0), ("soon", 20.0), ("", 20.0),
])
def test_the_deadline_is_read_from_the_environment(monkeypatch, value, expected):
    monkeypatch.setenv("USPS_CHECK_DEADLINE_S", value)
    assert _client(lambda r: _token()).check_deadline_s == expected


def test_no_wait_is_started_that_would_end_after_the_deadline():
    clock = FakeClock()
    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token()
        calls["address"] += 1
        return httpx.Response(503)

    client = _client(handler, clock=clock, check_deadline_s=5, max_total_wait_s=30)
    client._jitter = lambda ceiling: ceiling                    # waits of 1, 2, 4 ...
    result = asyncio.run(_check(client))
    assert client.slept == [1.0, 2.0], "a 4 s wait was started with 2 s left"
    assert calls["address"] == 3
    assert result.failure_kind == uc.FAILURE_UPSTREAM           # what USPS last said, not a timeout


def test_no_attempt_is_started_after_the_deadline():
    clock = FakeClock()
    calls = {"address": 0, "token": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            calls["token"] += 1
            return _token()
        calls["address"] += 1
        clock.advance(30)                                       # this attempt "took" 30 s
        return httpx.Response(401)                              # ... and asks for a new token

    client = _client(handler, clock=clock, check_deadline_s=20)
    result = asyncio.run(_check(client))
    assert result.failure_kind == uc.FAILURE_DEADLINE_EXCEEDED == "deadline_exceeded"
    assert calls == {"address": 1, "token": 1}, "another request was made after the deadline"
    assert result.available is False and result.method == "usps_error"
    assert result.standardized_street is None and result.dpv_confirmed is False
    assert "not a finding about the address" in result.error


@pytest.mark.parametrize("hang", ["address", "token"])
def test_a_request_that_hangs_is_cut_off_at_the_deadline(hang):
    """Real time, no fake clock: USPS never answers. The check returns at the
    deadline (1 s here), and the client is usable afterwards."""
    state = {"hang": True, "address": 0}

    async def handler(request):
        is_token = request.url.path == uc.OAUTH_ENDPOINT
        if state["hang"] and ((hang == "token") == is_token):
            await asyncio.sleep(60)
        if is_token:
            return _token()
        state["address"] += 1
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler, check_deadline_s=1, timeout_s=120)

    async def run():
        loop = asyncio.get_running_loop()
        started = loop.time()
        first = await _check(client)
        took = loop.time() - started
        state["hang"] = False
        second = await _check(client)                           # the token lock was released
        return first, took, second

    first, took, second = asyncio.run(run())
    assert first.failure_kind == uc.FAILURE_DEADLINE_EXCEEDED and first.available is False
    assert 0.9 <= took < 3.0, f"the check took {took:.1f} s against a 1 s deadline"
    assert client.circuit.consecutive_failures == 0             # reset by the success below
    assert second.available is True and second.method == "usps_api"


def test_running_out_of_time_counts_as_a_usps_failure_for_the_breaker():
    async def handler(request):
        await asyncio.sleep(60)

    client = _client(handler, check_deadline_s=1, timeout_s=120)
    result = asyncio.run(_check(client))
    assert result.failure_kind == uc.FAILURE_DEADLINE_EXCEEDED
    assert client.circuit.consecutive_failures == 1
    assert client.metrics.errors_total == 1 and client.metrics.fallback_total == 1


def test_the_deadline_also_bounds_a_slow_limiter():
    class Stuck:
        mode = "test"
        limit = 1

        async def acquire(self):
            await asyncio.sleep(60)

        async def block(self, seconds):
            return None

        def snapshot(self):
            return {"mode": "test"}

    calls = []
    client = _client(lambda r: calls.append(r) or _token(), token_quota=Stuck(),
                     check_deadline_s=1)
    result = asyncio.run(_check(client))
    assert result.failure_kind == uc.FAILURE_DEADLINE_EXCEEDED and calls == []


# == Flag off: the same in-memory behaviour, and no database at all ==================================

def test_with_the_flag_off_nothing_opens_a_database_connection(monkeypatch):
    """Grant, spent budget, 5xx retries, Retry-After block and health, with
    every way of reaching a database made to fail loudly."""
    monkeypatch.delenv("USPS_SHARED_QUOTA", raising=False)
    import asyncpg
    import sqlalchemy.ext.asyncio as sa_async

    import app.core.database as database

    def refuse(*args, **kwargs):
        raise AssertionError("the flag is off and something reached for the database")

    monkeypatch.setattr(database, "_get_engine", refuse)
    monkeypatch.setattr(database, "_get_session_maker", refuse)
    monkeypatch.setattr(database, "async_session_maker", refuse)
    monkeypatch.setattr(sa_async, "create_async_engine", refuse)
    monkeypatch.setattr(asyncpg, "connect", refuse)
    monkeypatch.setattr(asyncpg, "create_pool", refuse)
    monkeypatch.setattr(uq.PostgresQuotaStore, "acquire", refuse)
    monkeypatch.setattr(uq.PostgresQuotaStore, "block", refuse)

    clock = FakeClock()
    script = iter([httpx.Response(200, json=ADDRESS_OK),
                   httpx.Response(503), httpx.Response(200, json=ADDRESS_OK),
                   httpx.Response(429, headers={"Retry-After": "900"})])

    def handler(request):
        return _token() if request.url.path == uc.OAUTH_ENDPOINT else next(script)

    client = _client(handler, clock=clock, calls_per_hour=4)
    assert type(client.address_quota) is QuotaLimiter and type(client.token_quota) is QuotaLimiter

    async def run():
        return [await _check(client) for _ in range(5)]

    kinds = [r.failure_kind if not r.available else "ok" for r in asyncio.run(run())]
    assert kinds == ["ok", "ok", uc.FAILURE_RATE_LIMITED, uc.FAILURE_RETRY_AFTER_BLOCK,
                     uc.FAILURE_RETRY_AFTER_BLOCK]
    clock.advance(901)
    assert asyncio.run(_check(client)).failure_kind == uc.FAILURE_QUOTA_DEFERRED   # 4 of 4 used
    health = client.health(include_auth_detail=True)
    assert health["quota"]["addresses"]["mode"] == "memory"
    assert health["quota"]["addresses"]["shared_across_workers"] is False


def test_the_flag_is_off_unless_it_is_set(monkeypatch):
    monkeypatch.delenv("USPS_SHARED_QUOTA", raising=False)
    assert uq.shared_quota_setting() == "off"
    assert type(uq.build_quota_limiter("addresses", 60)) is QuotaLimiter


# == What reaches the logs ============================================================================

class _Leaky(Exception):
    """An exception whose message holds everything that must not be logged."""


def _leaky():
    inner = _Leaky(f"connection to {DSN} failed: password authentication failed; "
                   f"Authorization: Bearer {BEARER}; client_secret={SECRET}")
    outer = RuntimeError(f"(sqlalchemy.exc.OperationalError) {DSN} {SECRET}")
    outer.orig = inner
    return outer


class _LeakyStore:
    async def acquire(self, product, limit, window_s):
        raise _leaky()

    async def block(self, product, seconds):
        raise _leaky()


FORBIDDEN = (SECRET, CLIENT_ID, BEARER, DSN, "dbpassword-do-not-log", "db.internal.example",
             "password authentication failed", "Evergreen", "postgresql", "https://", "http://")


def _all_log_text(records):
    """Everything a handler could emit for these records: the formatted
    message, the raw arguments, and any attached exception."""
    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    parts = []
    for record in records:
        parts.append(formatter.format(record))
        parts.append(repr(record.args))
        parts.append(repr(record.__dict__.get("exc_text")))
    return "\n".join(parts)


def test_no_secret_token_url_or_exception_message_reaches_a_log_record(caplog):
    clock = FakeClock()
    store = _LeakyStore()
    usps_calls = []

    def handler(request):
        usps_calls.append(request)
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token()
        return httpx.Response(429, headers={"Retry-After": "600"},
                              json={"error": {"message": f"too many for {CLIENT_ID} {SECRET}"}})

    broken = _client(handler, clock=clock,
                     address_quota=PostgresQuotaLimiter("addresses", 60, store=store, clock=clock),
                     token_quota=PostgresQuotaLimiter("oauth", 60, store=store, clock=clock))
    # A second client whose limiter grants, so the token, a 429 and a block
    # that cannot be stored are all logged too.
    half = _client(handler, clock=clock,
                   address_quota=PostgresQuotaLimiter("addresses", 60, store=store, clock=clock))
    half.address_quota._store = type("Grants", (), {
        "acquire": staticmethod(lambda p, l, w: _granted()),
        "block": store.block})()

    async def run():
        await _check(broken)
        await _check(half)
        await _check(half)

    with caplog.at_level(logging.DEBUG):                       # every logger, every level
        asyncio.run(run())

    quota_records = [r for r in caplog.records if r.name == "docuaction.tefca.usps_quota"]
    client_records = [r for r in caplog.records if r.name == "docuaction.tefca.usps_v3"]
    assert len(quota_records) >= 2 and len(client_records) >= 2, "the scenario logged nothing"
    assert all(r.exc_info is None for r in quota_records), "a traceback was attached"
    text = _all_log_text(caplog.records)
    for forbidden in FORBIDDEN:
        assert forbidden not in text, f"{forbidden!r} reached the log"
    # What IS there: the product, a reason word and an exception class name.
    quota_text = _all_log_text(quota_records)
    assert "RuntimeError" in quota_text and "product=oauth" in quota_text
    snapshot = repr(broken.health(include_auth_detail=True)) + repr(half.health())
    for forbidden in FORBIDDEN:
        assert forbidden not in snapshot


async def _granted():
    return {"granted": True, "used": 1}


def test_the_quota_module_logs_only_fixed_text_and_named_fields():
    """Every log call in usps_quota.py passes a literal format string, and no
    call passes an exception object, `str(exc)` or `exc_info`."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(uq))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
             and n.func.value.id == "logger"]
    assert len(calls) >= 3
    for call in calls:
        assert call.func.attr in ("warning", "info", "error", "debug")
        assert call.func.attr != "exception"
        assert isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)
        assert not any(k.arg in ("exc_info", "stack_info") for k in call.keywords)
        for arg in call.args[1:]:
            assert not (isinstance(arg, ast.Name) and arg.id in ("exc", "e", "error"))
            assert not (isinstance(arg, ast.Call) and getattr(arg.func, "id", "") in ("str", "repr"))


# == Retry-After: a header that cannot be read ========================================================

@pytest.mark.parametrize("header", ["soon", "", " ", "-", "1e999", "nan", "inf", "0x10",
                                    "Wed, 99 Foo 2026 25:61:00 GMT", "12 seconds", "１２"])
def test_a_malformed_retry_after_blocks_nothing_and_falls_back_to_backoff(header):
    clock = FakeClock()
    blocks = []

    class Store:
        async def acquire(self, product, limit, window_s):
            return {"granted": True, "used": 1}

        async def block(self, product, seconds):
            blocks.append(seconds)

    calls = {"address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token()
        calls["address"] += 1
        if calls["address"] == 1:
            # Bytes: a non-ASCII str is refused by httpx and never reaches the parser.
            return httpx.Response(429, headers={"Retry-After": header.encode("utf-8")})
        return httpx.Response(200, json=ADDRESS_OK)

    client = _client(handler, clock=clock,
                     address_quota=PostgresQuotaLimiter("addresses", 60, store=Store(), clock=clock),
                     token_quota=PostgresQuotaLimiter("oauth", 60, store=Store(), clock=clock))
    client._jitter = lambda ceiling: ceiling
    result = asyncio.run(_check(client))
    assert result.available is True                             # retried on our own backoff
    assert client.slept == [1.0] and blocks == []
    assert client.address_quota.snapshot()["retry_after_block"] is False


def test_a_readable_retry_after_is_stored_once_and_capped():
    clock = FakeClock()
    blocks = []

    class Store:
        async def acquire(self, product, limit, window_s):
            return {"granted": True, "used": 1}

        async def block(self, product, seconds):
            blocks.append((product, seconds))

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            return _token()
        return httpx.Response(429, headers={"Retry-After": "999999999"})

    client = _client(handler, clock=clock,
                     address_quota=PostgresQuotaLimiter("addresses", 60, store=Store(), clock=clock),
                     token_quota=PostgresQuotaLimiter("oauth", 60, store=Store(), clock=clock))
    assert asyncio.run(_check(client)).failure_kind == uc.FAILURE_RATE_LIMITED
    assert blocks == [("addresses", uq.RETRY_AFTER_BLOCK_MAX_S)]


# == The window edge (in memory; the database edge is in the DB test file) ===========================

def test_a_call_exactly_one_window_old_no_longer_counts():
    clock = FakeClock()
    q = QuotaLimiter(1, window_s=3600, clock=clock)
    assert q.decide().granted is True
    clock.advance(3599.999)
    refused = q.decide()
    assert refused.state == "budget_used" and refused.retry_in_s == pytest.approx(0.001, abs=1e-6)
    clock.advance(0.001)                                        # exactly one window old
    assert q.decide().granted is True

"""USPS shared call budget, without a database (2026-12-05, review finding S-07).

The PostgreSQL limiter is driven through a store that keeps the same state the
table keeps, in memory, so its decisions, its bounds and its fail-closed
behaviour are tested with no database. The SQL itself is exercised against a
real PostgreSQL in test_usps_shared_quota_db_2026_12_05.py.

Every USPS response is CONTROLLED (httpx.MockTransport). No test calls USPS.
"""
from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest

from app.tefca_registry import usps_client as uc
from app.tefca_registry import usps_quota as uq
from app.tefca_registry.usps_client import USPSClient
from app.tefca_registry.usps_quota import (PostgresQuotaLimiter, QuotaDecision, QuotaLimiter,
                                           RefusingQuotaLimiter, build_quota_limiter)

SECRET = "client-secret-do-not-log-xyz789"
CLIENT_ID = "consumer-key-do-not-echo-123"
ADDRESS_OK = {"address": {"streetAddress": "123 N MAIN ST", "city": "SPRINGFIELD", "state": "VA",
                          "ZIPCode": "22150", "ZIPPlus4": "1234"},
              "additionalInfo": {"DPVConfirmation": "Y"}}


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class MemoryStore:
    """What the table holds, with the statements' rules, on one "database
    clock". Each operation yields to the event loop first, the way a database
    round trip does, so interleaving between workers is real."""

    def __init__(self, clock):
        self.clock = clock
        self.rows = {}
        self.acquires = 0
        self.blocks = 0

    async def acquire(self, product, limit, window_s):
        await asyncio.sleep(0)
        self.acquires += 1
        now = self.clock()
        row = self.rows.setdefault(product, {"call_times": [], "blocked_until": None})
        live = [t for t in row["call_times"] if t > now - window_s]
        blocked = row["blocked_until"] is not None and row["blocked_until"] > now
        if not blocked and len(live) < limit:
            row["call_times"] = live + [now]
            return {"granted": True, "used": len(row["call_times"])}
        return {"granted": False, "used": len(live),
                "blocked_s": max(0.0, (row["blocked_until"] or now) - now),
                "oldest_leaves_s": (min(live) + window_s - now) if live else 0.0}

    async def block(self, product, seconds):
        await asyncio.sleep(0)
        self.blocks += 1
        row = self.rows.setdefault(product, {"call_times": [], "blocked_until": None})
        row["blocked_until"] = max(row["blocked_until"] or 0.0, self.clock() + seconds)


class BrokenStore:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    async def acquire(self, product, limit, window_s):
        self.calls += 1
        raise self.exc

    async def block(self, product, seconds):
        self.calls += 1
        raise self.exc


class SlowStore:
    async def acquire(self, product, limit, window_s):
        await asyncio.sleep(30)

    async def block(self, product, seconds):
        await asyncio.sleep(30)


class Calls:
    def __init__(self, address=None):
        self.token = 0
        self.address = 0
        self._address = address or (lambda n: httpx.Response(200, json=ADDRESS_OK))

    def __call__(self, request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            self.token += 1
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        self.address += 1
        return self._address(self.address)


def _worker(usps, store, *, limit, clock) -> USPSClient:
    """One "worker": its own client, its own token, its own limiter objects -
    and the SAME store as every other worker."""
    client = USPSClient(
        client_id=CLIENT_ID, client_secret=SECRET, environment="production",
        transport=httpx.MockTransport(usps), clock=clock, wallclock=lambda: 1_800_000_000.0,
        address_quota=PostgresQuotaLimiter(uq.PRODUCT_ADDRESSES, limit, store=store, clock=clock),
        token_quota=PostgresQuotaLimiter(uq.PRODUCT_OAUTH, limit, store=store, clock=clock))
    client.slept = []

    async def _sleep(seconds):
        client.slept.append(seconds)

    client._sleep = _sleep
    return client


# -- The same contract for both limiters -------------------------------------------------

def _memory(limit, clock, window_s=100):
    return QuotaLimiter(limit, window_s=window_s, clock=clock)


def _shared(limit, clock, window_s=100):
    return PostgresQuotaLimiter("addresses", limit, window_s=window_s,
                                store=MemoryStore(clock), clock=clock)


@pytest.mark.parametrize("make", [_memory, _shared])
def test_both_limiters_keep_the_same_contract(make):
    clock = FakeClock()
    q = make(2, clock)

    async def run():
        assert (await q.acquire()) == QuotaDecision(True, "granted", 0.0)
        clock.advance(10)
        assert (await q.acquire()).granted is True
        refused = await q.acquire()
        assert refused == QuotaDecision(False, "budget_used", 90.0)   # the oldest leaves in 90 s
        clock.advance(90)                                             # rolling: one slot is back
        assert (await q.acquire()).granted is True
        assert (await q.acquire()).granted is False
        await q.block(500)
        clock.advance(200)                                            # budget is free again ...
        blocked = await q.acquire()
        assert blocked == QuotaDecision(False, "retry_after_block", 300.0)   # ... the block is not
        clock.advance(300)
        assert (await q.acquire()).granted is True

    asyncio.run(run())
    snap = q.snapshot()
    assert snap["limit_per_hour"] == 2
    assert snap["decisions"] == {"granted": 4, "budget_used": 2, "retry_after_block": 1,
                                 "limiter_unavailable": 0}


# -- Many workers, one budget ------------------------------------------------------------

def test_many_workers_sharing_one_store_never_exceed_the_limit():
    clock = FakeClock()
    usps = Calls()
    store = MemoryStore(clock)
    workers = [_worker(usps, store, limit=20, clock=clock) for _ in range(6)]

    async def run():
        return await asyncio.gather(*[
            workers[i % 6].standardize(f"{i} Main St", city="Springfield", state="VA")
            for i in range(90)])

    results = asyncio.run(run())
    assert usps.address == 20, "the workers together made more calls than the one budget"
    assert usps.token == 6                                   # one token each, all counted
    assert len(store.rows["oauth"]["call_times"]) == 6
    assert sum(r.available for r in results) == 20
    assert {r.failure_kind for r in results if not r.available} == {uc.FAILURE_QUOTA_DEFERRED}
    # In memory, the same six workers would have been allowed 6 x 20.
    assert sum(w.address_quota.snapshot()["decisions"]["granted"] for w in workers) == 20


def test_a_retry_after_seen_by_one_worker_stops_the_others():
    clock = FakeClock()
    usps = Calls(address=lambda n: httpx.Response(429, headers={"Retry-After": "1800"}))
    store = MemoryStore(clock)
    first, second = (_worker(usps, store, limit=60, clock=clock) for _ in range(2))

    async def check(client):
        return await client.standardize("1 Main St", city="Springfield", state="VA")

    assert asyncio.run(check(first)).failure_kind == uc.FAILURE_RATE_LIMITED
    told = asyncio.run(check(second))                        # never spoke to USPS itself
    assert told.failure_kind == uc.FAILURE_RETRY_AFTER_BLOCK
    assert "about 1800 s" in told.error
    assert usps.address == 1
    clock.advance(1801)
    asyncio.run(check(second))
    assert usps.address == 2


# -- Fail closed -----------------------------------------------------------------------------

class UndefinedTableError(Exception):
    """Named like asyncpg's; only the name is ever read."""


class _Wrapped(Exception):
    def __init__(self, orig):
        super().__init__("(sqlalchemy) relation does not exist host=db.internal password=hunter2")
        self.orig = orig


@pytest.mark.parametrize("exc,reason", [
    (ConnectionRefusedError("host=db.internal password=hunter2"), "other"),
    (_Wrapped(UndefinedTableError("usps_call_quota")), "table_missing"),
    (TimeoutError("pool"), "timeout"),
])
def test_an_unreachable_limiter_means_no_usps_call(exc, reason, caplog):
    clock = FakeClock()
    usps = Calls()
    client = _worker(usps, BrokenStore(exc), limit=60, clock=clock)
    with caplog.at_level("DEBUG"):
        result = asyncio.run(client.standardize("1 Main St", city="Springfield", state="VA"))
    assert result.failure_kind == uc.FAILURE_QUOTA_UNAVAILABLE
    assert result.available is False and result.method == "usps_error"
    assert result.standardized_street is None and result.dpv_confirmed is False
    assert usps.token == 0 and usps.address == 0, "an outbound call was made without a grant"
    assert client.circuit.consecutive_failures == 0
    snap = client.token_quota.snapshot()
    assert snap["last_state"] == "limiter_unavailable"
    assert snap["last_error"] == type(exc).__name__          # the class name, never the message
    assert snap["unavailable_reasons"][reason] == 1
    health = json.dumps(client.health(include_auth_detail=True))
    for leaked in ("hunter2", "db.internal", SECRET, CLIENT_ID):
        assert leaked not in health and leaked not in caplog.text and leaked not in result.error
    assert client.health()["status"].startswith("Call limiter unavailable")


def test_a_slow_limiter_is_given_up_on_and_no_call_is_made():
    usps = Calls()
    clock = FakeClock()
    limiter = PostgresQuotaLimiter("addresses", 60, store=SlowStore(), timeout_s=0.05, clock=clock)

    async def run():
        loop = asyncio.get_running_loop()
        started = loop.time()
        decision = await limiter.acquire()
        return decision, loop.time() - started

    decision, took = asyncio.run(run())
    assert decision == QuotaDecision(False, "limiter_unavailable", 0.0)
    assert took < 2.0, "the wait for the limiter was not bounded"
    assert limiter.snapshot()["unavailable_reasons"]["timeout"] == 1
    assert usps.address == 0


def test_the_limiter_is_tried_once_per_attempt_and_never_retried():
    store = BrokenStore(ConnectionRefusedError())
    limiter = PostgresQuotaLimiter("addresses", 60, store=store, clock=FakeClock())
    assert asyncio.run(limiter.acquire()).state == "limiter_unavailable"
    assert store.calls == 1


def test_there_is_no_fallback_to_a_local_count():
    """Unavailable stays unavailable however often it is asked: nothing is
    granted from this worker's own memory."""
    limiter = PostgresQuotaLimiter("addresses", 60, store=BrokenStore(OSError()), clock=FakeClock())

    async def run():
        return [await limiter.acquire() for _ in range(5)]

    assert {d.state for d in asyncio.run(run())} == {"limiter_unavailable"}
    assert limiter.snapshot()["decisions"]["granted"] == 0


def test_a_block_that_cannot_be_stored_is_still_honoured_by_the_worker_that_saw_it():
    clock = FakeClock()
    store = MemoryStore(clock)
    limiter = PostgresQuotaLimiter("addresses", 60, store=store, clock=clock)

    async def failing_block(product, seconds):
        raise ConnectionResetError("password=hunter2")

    store.block = failing_block

    async def run():
        await limiter.block(600)                              # must not raise
        return await limiter.acquire()

    decision = asyncio.run(run())
    assert decision.state == "retry_after_block" and decision.retry_in_s == 600
    assert store.acquires == 0                                # refused before any round trip
    assert "hunter2" not in json.dumps(limiter.snapshot())


def test_a_stored_block_is_capped():
    clock = FakeClock()
    store = MemoryStore(clock)
    limiter = PostgresQuotaLimiter("addresses", 60, store=store, clock=clock)
    asyncio.run(limiter.block(31_536_000))
    assert store.rows["addresses"]["blocked_until"] - clock() == uq.RETRY_AFTER_BLOCK_MAX_S
    assert uq.RETRY_AFTER_BLOCK_MAX_S <= 86_400


def test_the_shared_limit_is_capped_at_what_the_row_may_hold():
    assert PostgresQuotaLimiter("addresses", 50_000, store=MemoryStore(FakeClock())).limit == 1000
    assert PostgresQuotaLimiter("addresses", 0, store=MemoryStore(FakeClock())).limit == 1
    assert uq.SHARED_LIMIT_MAX == 1000


# -- The switch ------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no", " OFF "])
def test_off_or_unset_is_the_in_memory_limiter(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("USPS_SHARED_QUOTA", raising=False)
    else:
        monkeypatch.setenv("USPS_SHARED_QUOTA", value)
    limiter = build_quota_limiter("addresses", 60)
    assert type(limiter) is QuotaLimiter
    assert limiter.snapshot()["shared_across_workers"] is False


@pytest.mark.parametrize("value", ["1", "true", "on", "yes", " On "])
def test_on_is_the_shared_limiter(monkeypatch, value):
    monkeypatch.setenv("USPS_SHARED_QUOTA", value)
    monkeypatch.setenv("USPS_CALLS_PER_HOUR", "45")
    client = USPSClient(client_id=CLIENT_ID, client_secret=SECRET,
                        transport=httpx.MockTransport(Calls()))
    assert type(client.address_quota) is PostgresQuotaLimiter
    assert type(client.token_quota) is PostgresQuotaLimiter
    assert (client.address_quota.product, client.token_quota.product) == ("addresses", "oauth")
    assert client.address_quota.limit == 45
    snap = client.health()["quota"]["addresses"]              # no database call is made here
    assert snap["mode"] == "shared_postgres" and snap["shared_across_workers"] is True


@pytest.mark.parametrize("value", ["enabled", "2", "tru", "shared", "postgres"])
def test_an_unrecognised_value_grants_nothing(monkeypatch, value):
    monkeypatch.setenv("USPS_SHARED_QUOTA", value)
    usps = Calls()
    client = USPSClient(client_id=CLIENT_ID, client_secret=SECRET,
                        transport=httpx.MockTransport(usps))
    assert type(client.address_quota) is RefusingQuotaLimiter
    result = asyncio.run(client.standardize("1 Main St", city="Springfield", state="VA"))
    assert result.failure_kind == uc.FAILURE_QUOTA_UNAVAILABLE
    assert usps.token == 0 and usps.address == 0
    assert client.health()["quota"]["addresses"]["mode"] == "invalid_configuration"


def test_the_default_client_does_not_touch_the_database(monkeypatch):
    monkeypatch.delenv("USPS_SHARED_QUOTA", raising=False)
    import app.core.database as database

    def no_engine():
        raise AssertionError("the in-memory limiter asked for a database engine")

    monkeypatch.setattr(database, "_get_engine", no_engine)
    usps = Calls()
    client = USPSClient(client_id=CLIENT_ID, client_secret=SECRET,
                        transport=httpx.MockTransport(usps))
    assert asyncio.run(client.standardize("1 Main St", city="X", state="VA")).available is True


# -- What is reported -------------------------------------------------------------------------

def test_the_snapshot_holds_counts_and_states_only():
    clock = FakeClock()
    usps = Calls()
    client = _worker(usps, MemoryStore(clock), limit=1, clock=clock)

    async def run():
        for _ in range(2):
            await client.standardize("742 Evergreen Terrace", city="Springfield", state="VA")

    asyncio.run(run())
    snap = client.address_quota.snapshot()
    assert set(snap) == {"mode", "shared_across_workers", "limit_per_hour", "used_in_window",
                         "used_in_window_is", "retry_in_s", "retry_after_block", "last_state",
                         "last_error", "unavailable_reasons", "decisions"}
    assert snap["used_in_window"] == 1 and snap["last_state"] == "budget_used"
    assert snap["retry_in_s"] == 3600
    text = json.dumps(client.health())
    assert "Evergreen" not in text and SECRET not in text and CLIENT_ID not in text


# -- The statements ----------------------------------------------------------------------------

def test_the_grant_is_one_statement_that_checks_and_counts_together():
    sql = " ".join(uq._ACQUIRE_SQL.split())
    assert sql.count(";") == 0
    assert sql.startswith("INSERT INTO usps_call_quota AS q")
    assert "ON CONFLICT (product) DO UPDATE" in sql
    where = sql.split("DO UPDATE", 1)[1].split(" WHERE (q.blocked_until", 1)[1]
    assert "< CAST(:limit AS integer)" in where and sql.rstrip().endswith("AS used")
    assert "RETURNING" in sql


def test_every_time_is_the_databases_and_nothing_is_deleted():
    for sql in (uq._ACQUIRE_SQL, uq._STATE_SQL, uq._BLOCK_SQL):
        assert "statement_timestamp()" in sql
        assert not re.search(r"\b(now\(\)|current_timestamp|clock_timestamp|DELETE|TRUNCATE)\b",
                             sql, re.I)
        assert set(re.findall(r"(?<!:):(\w+)", sql)) <= {"product", "window_s", "limit", "seconds"}
    assert "SELECT" in uq._STATE_SQL and "UPDATE" not in uq._STATE_SQL.upper().replace(
        "UPDATED_AT", "")


def test_no_model_is_registered_for_the_table():
    """Startup runs Base.metadata.create_all; a model would create the table
    outside Alembic."""
    import app.main  # noqa: F401 — registers every model the application has
    from app.core.database import Base
    assert uq.TABLE not in Base.metadata.tables


# -- The migration ------------------------------------------------------------------------------

def test_the_migration_is_in_the_single_chain_and_fits_the_version_column():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    assert len(scripts.get_heads()) == 1
    assert "20261205_usps_call_quota" in {r.revision for r in scripts.walk_revisions()}
    revision = scripts.get_revision("20261205_usps_call_quota")
    assert revision.down_revision == "20261130_iqvia_flg07_outcome"
    assert len(revision.revision) <= 32
    assert revision.module.MAX_CALL_TIMES == uq.SHARED_LIMIT_MAX
    assert revision.module.TABLE == uq.TABLE


def test_the_table_is_in_the_production_ownership_inventory():
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "prod_legacy_convergence.py"
    source = path.read_text(encoding="utf-8")
    owner = source.split("AREA1_OWNER_TABLES", 1)[1].split("}", 1)[0]
    creates = source.split("MANAGED_CHAIN_CREATES", 1)[1].split("}", 1)[0]
    assert '"usps_call_quota"' in owner and '"usps_call_quota"' in creates
    assert importlib.util.find_spec("app.tefca_registry.usps_quota") is not None

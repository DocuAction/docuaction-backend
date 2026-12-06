"""USPS shared call budget against a real PostgreSQL (2026-12-05, review finding S-07).

Needs the schema at head (migration 20261205_usps_call_quota). Skipped with
"No database reachable" where there is none.

Every "worker" here has its OWN connections and they are awaited together, so
the row lock really does serialise independent transactions. Rows are COMMITTED
under product keys made for this test run (`t:<hex>`) and deleted afterwards;
the application's own rows ('addresses', 'oauth') are never touched.

Every USPS response is CONTROLLED (httpx.MockTransport). No test calls USPS.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.tefca_registry import usps_client as uc
from app.tefca_registry import usps_quota as uq
from app.tefca_registry.usps_client import USPSClient
from app.tefca_registry.usps_quota import PostgresQuotaLimiter, PostgresQuotaStore

pytestmark = pytest.mark.regression

ADDRESS_OK = {"address": {"streetAddress": "123 N MAIN ST", "city": "SPRINGFIELD", "state": "VA",
                          "ZIPCode": "22150", "ZIPPlus4": "1234"},
              "additionalInfo": {"DPVConfirmation": "Y"}}


def _url():
    from app.core.database import _normalize_url
    return _normalize_url(os.environ["DATABASE_URL"])


@pytest.fixture
async def db(db_required):
    """A pooled engine for the limiter (so the pool can be inspected), a
    superuser-side connection factory for set-up, and a fresh product key."""
    engine = create_async_engine(_url(), pool_size=10, max_overflow=40)
    admin = create_async_engine(_url(), poolclass=NullPool)
    keys = []

    class Db:
        pass

    def key():
        keys.append(f"t:{uuid.uuid4().hex[:20]}")
        return keys[-1]

    def limiter(product, limit, **kw):
        kw.setdefault("timeout_s", 15.0)                # generous: the test is not about speed
        store = PostgresQuotaStore(engine_factory=lambda: engine,
                                   statement_timeout_s=kw["timeout_s"] * 0.75)
        return PostgresQuotaLimiter(product, limit, store=store, **kw)

    async def row(product):
        async with admin.connect() as conn:
            return (await conn.execute(text(
                "SELECT cardinality(call_times), blocked_until, "
                "       EXTRACT(EPOCH FROM (blocked_until - now())) "
                "  FROM usps_call_quota WHERE product = :p"), {"p": product})).first()

    out = Db()
    out.engine, out.admin, out.key, out.limiter, out.row = engine, admin, key, limiter, row
    try:
        yield out
    finally:
        async with admin.begin() as conn:
            await conn.execute(text("DELETE FROM usps_call_quota WHERE product = ANY(:k)"),
                               {"k": keys})
        await engine.dispose()
        await admin.dispose()


# -- Atomic under real concurrency ---------------------------------------------------------

async def test_fifty_concurrent_acquires_grant_exactly_the_limit(db):
    product = db.key()
    workers = [db.limiter(product, 20) for _ in range(5)]
    decisions = await asyncio.gather(*[workers[i % 5].acquire() for i in range(50)])
    assert sum(d.granted for d in decisions) == 20
    assert {d.state for d in decisions if not d.granted} == {"budget_used"}
    assert all(0 < d.retry_in_s <= 3600 for d in decisions if not d.granted)
    assert (await db.row(product))[0] == 20
    assert sum(w.snapshot()["decisions"]["granted"] for w in workers) == 20


async def test_the_first_ever_call_is_not_granted_twice(db):
    """No row yet: every worker races to INSERT it. One grant, not one each."""
    product = db.key()
    decisions = await asyncio.gather(*[db.limiter(product, 1).acquire() for _ in range(30)])
    assert sum(d.granted for d in decisions) == 1
    assert (await db.row(product))[0] == 1


async def test_repeated_rounds_stay_at_the_limit(db):
    product = db.key()
    limiter = db.limiter(product, 7)
    granted = 0
    for _ in range(4):
        granted += sum(d.granted for d in await asyncio.gather(
            *[limiter.acquire() for _ in range(15)]))
    assert granted == 7 and (await db.row(product))[0] == 7


# -- Rolling window on the database clock ------------------------------------------------------

async def test_calls_older_than_the_window_leave_and_younger_ones_do_not(db):
    product = db.key()
    limiter = db.limiter(product, 2)
    assert (await limiter.acquire()).granted and (await limiter.acquire()).granted
    assert (await limiter.acquire()).state == "budget_used"
    async with db.admin.begin() as conn:                       # age one call past the hour,
        await conn.execute(text(                               # the other to 10 s short of it
            "UPDATE usps_call_quota SET call_times = ARRAY[now() - interval '3601 seconds', "
            "now() - interval '3590 seconds'] WHERE product = :p"), {"p": product})
    assert (await limiter.acquire()).granted is True           # the first slot is back
    refused = await limiter.acquire()
    assert refused.state == "budget_used" and 5 < refused.retry_in_s <= 10
    assert (await db.row(product))[0] == 2                     # the aged-out call was dropped


async def test_a_worker_clock_that_is_wrong_changes_nothing(db):
    product = db.key()
    wrong = db.limiter(product, 1, clock=lambda: 9e12)         # a monotonic clock far in the future
    right = db.limiter(product, 1)
    assert (await wrong.acquire()).granted is True
    assert (await right.acquire()).state == "budget_used"


# -- Retry-After is shared ------------------------------------------------------------------------

async def test_a_block_written_by_one_worker_refuses_the_others(db):
    product = db.key()
    first, second = db.limiter(product, 60), db.limiter(product, 60)
    await first.block(120)
    decision = await second.acquire()
    assert decision.state == "retry_after_block" and 100 < decision.retry_in_s <= 120
    await first.block(30)                                      # a shorter one never shortens it
    assert 100 < (await db.row(product))[2] <= 120
    async with db.admin.begin() as conn:
        await conn.execute(text("UPDATE usps_call_quota SET blocked_until = now() - interval "
                                "'1 second' WHERE product = :p"), {"p": product})
    assert (await second.acquire()).granted is True


async def test_an_absurd_retry_after_is_stored_capped(db):
    product = db.key()
    await db.limiter(product, 60).block(31_536_000)
    assert (await db.row(product))[2] <= uq.RETRY_AFTER_BLOCK_MAX_S <= 86_400


# -- Fail closed --------------------------------------------------------------------------------

def _usps():
    seen = {"token": 0, "address": 0}

    def handler(request):
        if request.url.path == uc.OAUTH_ENDPOINT:
            seen["token"] += 1
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        seen["address"] += 1
        return httpx.Response(200, json=ADDRESS_OK)

    return seen, handler


def _client(handler, address_quota, token_quota) -> USPSClient:
    return USPSClient(client_id="consumer-key-do-not-echo-123",
                      client_secret="client-secret-do-not-log-xyz789",
                      environment="production", transport=httpx.MockTransport(handler),
                      address_quota=address_quota, token_quota=token_quota)


async def test_a_database_without_the_table_means_no_usps_call(db_required):
    """The flag on before the migration is applied: nothing is called."""
    elsewhere = create_async_engine(make_url(_url()).set(database="postgres"), poolclass=NullPool)
    store = PostgresQuotaStore(engine_factory=lambda: elsewhere)
    seen, handler = _usps()
    client = _client(handler, PostgresQuotaLimiter("addresses", 60, store=store, timeout_s=10),
                     PostgresQuotaLimiter("oauth", 60, store=store, timeout_s=10))
    try:
        result = await client.standardize("1 Main St", city="Springfield", state="VA")
    finally:
        await client.aclose()
        await elsewhere.dispose()
    assert result.failure_kind == uc.FAILURE_QUOTA_UNAVAILABLE and result.available is False
    assert seen == {"token": 0, "address": 0}
    assert client.token_quota.snapshot()["unavailable_reasons"]["table_missing"] == 1


async def test_an_unreachable_database_means_no_usps_call_and_a_bounded_wait(db_required):
    nowhere = create_async_engine(make_url(_url()).set(host="127.0.0.1", port=1),
                                  poolclass=NullPool)
    store = PostgresQuotaStore(engine_factory=lambda: nowhere)
    seen, handler = _usps()
    client = _client(handler, PostgresQuotaLimiter("addresses", 60, store=store, timeout_s=1.0),
                     PostgresQuotaLimiter("oauth", 60, store=store, timeout_s=1.0))
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        result = await client.standardize("1 Main St", city="Springfield", state="VA")
    finally:
        await client.aclose()
        await nowhere.dispose()
    assert result.failure_kind == uc.FAILURE_QUOTA_UNAVAILABLE
    assert seen == {"token": 0, "address": 0}
    assert loop.time() - started < 5.0


async def test_a_held_row_lock_times_out_closed_and_gives_the_connections_back(db):
    product = db.key()
    assert (await db.limiter(product, 60).acquire()).granted
    limiter = db.limiter(product, 60, timeout_s=0.4)
    async with db.admin.connect() as holder:
        await holder.execute(text("SELECT 1 FROM usps_call_quota WHERE product = :p FOR UPDATE"),
                             {"p": product})
        decisions = await asyncio.gather(*[limiter.acquire() for _ in range(6)])
        await holder.rollback()
    assert {d.state for d in decisions} == {"limiter_unavailable"}
    assert limiter.snapshot()["unavailable_reasons"]["timeout"] == 6
    await asyncio.sleep(0.2)
    assert db.engine.pool.checkedout() == 0, "a timed-out limiter call kept its connection"
    assert (await db.row(product))[0] == 1                     # nothing was counted
    assert (await db.limiter(product, 60).acquire()).granted   # and it works again


async def test_a_cancelled_wait_gives_its_connection_back(db):
    """`wait_for` is the backstop: here the database would wait far longer."""
    product = db.key()
    assert (await db.limiter(product, 60).acquire()).granted
    store = PostgresQuotaStore(engine_factory=lambda: db.engine, statement_timeout_s=30)
    limiter = PostgresQuotaLimiter(product, 60, store=store, timeout_s=0.3)
    async with db.admin.connect() as holder:
        await holder.execute(text("SELECT 1 FROM usps_call_quota WHERE product = :p FOR UPDATE"),
                             {"p": product})
        decisions = await asyncio.gather(*[limiter.acquire() for _ in range(4)])
        await holder.rollback()
    assert {d.state for d in decisions} == {"limiter_unavailable"}
    await asyncio.sleep(0.5)
    assert db.engine.pool.checkedout() == 0
    assert (await db.row(product))[0] == 1
    assert (await db.limiter(product, 60).acquire()).granted


# -- Whole client, several workers ------------------------------------------------------------------

async def test_three_workers_with_their_own_clients_share_one_budget(db):
    address_key, token_key = db.key(), db.key()
    seen, handler = _usps()
    workers = [_client(handler, db.limiter(address_key, 5), db.limiter(token_key, 5))
               for _ in range(3)]
    try:
        results = await asyncio.gather(*[
            workers[i % 3].standardize(f"{i} Main St", city="Springfield", state="VA")
            for i in range(24)])
    finally:
        for worker in workers:
            await worker.aclose()
    assert seen["address"] == 5, "three workers made more address calls than the one budget"
    assert seen["token"] == 3                                  # one token each, all counted
    assert (await db.row(token_key))[0] == 3
    assert sum(r.available for r in results) == 5
    assert {r.failure_kind for r in results if not r.available} == {uc.FAILURE_QUOTA_DEFERRED}


# -- The table as migrated -----------------------------------------------------------------------------

async def test_the_application_role_can_use_the_table_and_is_granted_no_delete(db):
    app_role = os.getenv("DB_APP_ROLE", "docuaction_app")
    product = db.key()
    async with db.admin.connect() as conn:
        grants = {r[0] for r in (await conn.execute(text(
            "SELECT privilege_type FROM information_schema.role_table_grants "
            " WHERE table_name = 'usps_call_quota' AND grantee = :r"), {"r": app_role})).all()}
        owner = (await conn.execute(text(
            "SELECT tableowner FROM pg_tables WHERE tablename = 'usps_call_quota'"))).scalar()
        if owner == app_role:
            pytest.skip("this database re-owned the table to the application role "
                        "(ci_runtime_acl.sql); grants do not bind an owner")
        assert grants == {"SELECT", "INSERT", "UPDATE"}
        await conn.execute(text(f'SET ROLE "{app_role}"'))
        row = (await conn.execute(text(uq._ACQUIRE_SQL),
                                  {"product": product, "limit": 1, "window_s": 3600.0})).first()
        assert row is not None and row[0] == 1
        await conn.execute(text(uq._BLOCK_SQL), {"product": product, "seconds": 5.0})
        assert (await conn.execute(text(uq._STATE_SQL),
                                   {"product": product, "window_s": 3600.0})).first()[0] == 1
        await conn.commit()
        await conn.execute(text(f'SET ROLE "{app_role}"'))
        with pytest.raises(Exception) as denied:
            await conn.execute(text("DELETE FROM usps_call_quota WHERE product = :p"),
                               {"p": product})
        assert "permission denied" in str(denied.value)
        await conn.rollback()


async def test_the_table_refuses_what_the_limiter_never_writes(db):
    async with db.admin.connect() as conn:
        for bad in ("INSERT INTO usps_call_quota (product) VALUES ('Has Space')",
                    "INSERT INTO usps_call_quota (product) VALUES ('')",
                    "INSERT INTO usps_call_quota (product, call_times) "
                    "SELECT 't:too-many', array_agg(now()) FROM generate_series(1, 1001)"):
            with pytest.raises(Exception) as refused:
                await conn.execute(text(bad))
            assert "ck_usps_call_quota" in str(refused.value)
            await conn.rollback()
        columns = {r[0]: r[1] for r in (await conn.execute(text(
            "SELECT column_name, data_type FROM information_schema.columns "
            " WHERE table_name = 'usps_call_quota'"))).all()}
    assert columns == {"product": "character varying", "call_times": "ARRAY",
                       "blocked_until": "timestamp with time zone",
                       "updated_at": "timestamp with time zone"}

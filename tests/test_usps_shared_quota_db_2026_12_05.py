"""USPS shared call budget against a real PostgreSQL (2026-12-05, review finding S-07).

Needs nothing but DATABASE_URL, with the schema at head (migration
20261205_usps_call_quota). Skipped with "No database reachable" where there is
no database. Where there IS a database and the table is not in it, every test
here FAILS: a configured database without the migration is a broken set-up,
not a reason to skip.

Every "worker" here has its OWN connections and they are awaited together, so
the row lock really does serialise independent transactions. Rows are COMMITTED
under product keys made for this test run (`t:<hex>`) and deleted afterwards;
the application's own rows ('addresses', 'oauth') are never touched.

Every USPS response is CONTROLLED (httpx.MockTransport). No test calls USPS.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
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
    async with admin.connect() as conn:
        present = (await conn.execute(text(
            "SELECT to_regclass('public.usps_call_quota') IS NOT NULL"))).scalar()
    if not present:
        await engine.dispose()
        await admin.dispose()
        pytest.fail("A database is configured but the table usps_call_quota is not in it. "
                    "Apply migration 20261205_usps_call_quota (alembic upgrade head). "
                    "This is a failure, not a skip.")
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
    assert client.circuit.consecutive_failures == 0 and client.circuit.status == "closed"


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
    assert client.circuit.consecutive_failures == 0 and client.circuit.status == "closed"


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
        # Some harnesses re-own every ordinary table to the application role
        # (scripts/ci_runtime_acl.sql). An owner holds every privilege, so the
        # grant list and the DELETE refusal are only checked where the table is
        # still owned by the migration role. The application role must be able
        # to USE the table either way.
        owned_by_app = owner == app_role
        if not owned_by_app:
            assert grants == {"SELECT", "INSERT", "UPDATE"}
        await conn.execute(text(f'SET ROLE "{app_role}"'))
        row = (await conn.execute(text(uq._ACQUIRE_SQL),
                                  {"product": product, "limit": 1, "window_s": 3600.0})).first()
        assert row is not None and row[0] == 1
        await conn.execute(text(uq._BLOCK_SQL), {"product": product, "seconds": 5.0})
        assert (await conn.execute(text(uq._STATE_SQL),
                                   {"product": product, "window_s": 3600.0})).first()[0] == 1
        await conn.commit()
        if not owned_by_app:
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


# == Verification pass 2026-12-06 =====================================================================

# -- Several OS processes ---------------------------------------------------------------------------

async def test_separate_os_processes_share_one_budget(db):
    """Four Python processes, each with its own engine and connection pool,
    start together and each try 12 times. Limit 10: ten grants in all."""
    product = db.key()
    worker = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "usps_quota_process_worker.py")
    processes, attempts, limit = 4, 12, 10
    start_at = time.time() + 12.0                      # room for four interpreters to start
    running = [subprocess.Popen(
        [sys.executable, worker, product, str(limit), str(attempts), repr(start_at)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ))
        for _ in range(processes)]
    loop = asyncio.get_running_loop()
    outputs = await asyncio.gather(*[
        loop.run_in_executor(None, lambda p=p: p.communicate(timeout=180)) for p in running])
    reports = []
    for process, (out, err) in zip(running, outputs):
        assert process.returncode == 0, err.decode("utf-8", "replace")[-600:]
        reports.append(json.loads(out.decode().strip().splitlines()[-1]))
    assert len({r["pid"] for r in reports}) == processes, "the workers were not separate processes"
    granted = sum(r["counts"].get("granted", 0) for r in reports)
    refused = sum(r["counts"].get("budget_used", 0) for r in reports)
    assert granted == limit, f"{processes} processes were granted {granted} calls at limit {limit}"
    assert refused == processes * attempts - limit          # nothing unavailable, nothing lost
    assert (await db.row(product))[0] == limit


# -- Transactions ---------------------------------------------------------------------------------------

async def test_a_caller_that_rolls_back_does_not_get_its_slot_back(db):
    """The request's own transaction rolls back after the limiter granted a
    call. The call was (or may have been) made, so the slot stays spent."""
    product = db.key()
    limiter = db.limiter(product, 1)
    async with db.admin.connect() as request:              # the "request" transaction
        await request.execute(text("CREATE TEMP TABLE request_work (n int) ON COMMIT DROP"))
        await request.execute(text("INSERT INTO request_work VALUES (1)"))
        assert (await limiter.acquire()).granted is True
        await request.rollback()
    assert (await db.row(product))[0] == 1
    assert (await limiter.acquire()).state == "budget_used"


async def test_the_limiter_runs_read_committed_on_its_own_connection(db):
    product = db.key()
    seen = {}

    class Recording(PostgresQuotaStore):
        async def acquire(self, product, limit, window_s):
            async with self._engine().connect() as conn:
                seen["isolation"] = (await conn.execute(text(
                    "SHOW transaction_isolation"))).scalar()
            return await super().acquire(product, limit, window_s)

    limiter = PostgresQuotaLimiter(product, 5, timeout_s=15,
                                   store=Recording(engine_factory=lambda: db.engine,
                                                   statement_timeout_s=10))
    assert (await limiter.acquire()).granted is True
    assert seen["isolation"] == "read committed"


@pytest.mark.parametrize("level", ["REPEATABLE READ", "SERIALIZABLE"])
async def test_a_stricter_isolation_level_never_grants_more_than_the_limit(db, level):
    """Not the configured level, but if someone raises it: a worker that loses
    the race gets a serialization error, which is "no answer" (fail closed).
    The limit is never exceeded, and what was granted is what is stored."""
    product = db.key()
    strict = create_async_engine(_url(), pool_size=10, max_overflow=40, isolation_level=level)
    limiter = PostgresQuotaLimiter(product, 8, timeout_s=15, store=PostgresQuotaStore(
        engine_factory=lambda: strict, statement_timeout_s=10))
    try:
        decisions = await asyncio.gather(*[limiter.acquire() for _ in range(30)])
    finally:
        await strict.dispose()
    granted = sum(d.granted for d in decisions)
    assert 1 <= granted <= 8
    assert {d.state for d in decisions} <= {"granted", "budget_used", "limiter_unavailable"}
    assert (await db.row(product))[0] == granted


async def test_mixed_grants_and_blocks_on_two_products_never_deadlock(db):
    """Every operation locks exactly one row for one statement, so there is no
    lock order to get wrong. 120 interleaved operations all finish, none
    reports the limiter unavailable."""
    a, b = db.key(), db.key()
    workers = [(db.limiter(a, 15), db.limiter(b, 15)) for _ in range(4)]

    async def one(i):
        first, second = workers[i % 4] if i % 2 else tuple(reversed(workers[i % 4]))
        out = [await first.acquire()]
        if i % 10 == 0:
            await second.block(0)                          # a zero-length block: a write, no effect
        out.append(await second.acquire())
        return out

    results = await asyncio.wait_for(asyncio.gather(*[one(i) for i in range(60)]), timeout=60)
    states = [d.state for pair in results for d in pair]
    assert "limiter_unavailable" not in states
    assert states.count("granted") == 30
    assert (await db.row(a))[0] == 15 and (await db.row(b))[0] == 15
    assert db.engine.pool.checkedout() == 0


# -- The window edge, on the database clock ------------------------------------------------------------------

async def test_a_grant_leaves_the_window_when_it_is_exactly_one_window_old(db):
    """A real 4-second window, timed by the database: full, still full before
    the oldest grant is 4 s old, one slot back after. The margins are wide
    (over a second each way) so a slow machine does not change the answer."""
    product = db.key()
    limiter = db.limiter(product, 2, window_s=4.0)
    assert (await limiter.acquire()).granted
    await asyncio.sleep(1.5)
    assert (await limiter.acquire()).granted
    refused = await limiter.acquire()
    assert refused.state == "budget_used" and 0.0 < refused.retry_in_s <= 2.5
    await asyncio.sleep(max(0.0, refused.retry_in_s - 1.2))
    assert (await limiter.acquire()).state == "budget_used"    # the oldest is not yet 4 s old
    await asyncio.sleep(1.6)
    assert (await limiter.acquire()).granted is True             # now it is: one slot, not two
    assert (await limiter.acquire()).state == "budget_used"
    assert (await db.row(product))[0] == 2                       # the expired grant was dropped


async def test_the_edge_itself_is_outside_the_window(db):
    """`t > now - window`: a grant exactly one window old no longer counts.
    Set in one statement so both sides use the same database instant."""
    product = db.key()
    async with db.admin.begin() as conn:
        counted = (await conn.execute(text(
            "WITH w AS (SELECT statement_timestamp() AS now) "
            "SELECT (SELECT count(*) FROM unnest(ARRAY[w.now - interval '3600 seconds', "
            "        w.now - interval '3599.999 seconds']) AS t "
            "         WHERE t > w.now - make_interval(secs => 3600.0)) FROM w"))).scalar()
    assert counted == 1
    assert "WHERE t > statement_timestamp()" in " ".join(uq._ACQUIRE_SQL.split())
    assert product.startswith("t:")


# -- Database failures: all closed, breaker untouched -------------------------------------------------------

async def test_a_role_without_permission_means_no_usps_call(db):
    """The table is there but this connection may not use it."""
    role = f"usps_quota_noperm_{uuid.uuid4().hex[:10]}"
    async with db.admin.begin() as conn:
        await conn.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
    denied = create_async_engine(_url(), poolclass=NullPool,
                                 connect_args={"server_settings": {"role": role}})
    store = PostgresQuotaStore(engine_factory=lambda: denied, statement_timeout_s=10)
    seen, handler = _usps()
    client = _client(handler, PostgresQuotaLimiter("addresses", 60, store=store, timeout_s=15),
                     PostgresQuotaLimiter("oauth", 60, store=store, timeout_s=15))
    try:
        result = await client.standardize("1 Main St", city="Springfield", state="VA")
    finally:
        await client.aclose()
        await denied.dispose()
        async with db.admin.begin() as conn:
            await conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
    assert result.failure_kind == uc.FAILURE_QUOTA_UNAVAILABLE and result.available is False
    assert seen == {"token": 0, "address": 0}
    snap = client.token_quota.snapshot()
    assert snap["last_state"] == "limiter_unavailable"
    assert snap["unavailable_reasons"] == {"timeout": 0, "table_missing": 0, "other": 1}
    assert "permission" not in json.dumps(client.health())   # the class name, never the message
    assert client.circuit.consecutive_failures == 0 and client.circuit.status == "closed"


async def test_a_database_slower_than_the_bound_means_no_usps_call(db):
    """Whole client, row lock held elsewhere: the check ends closed inside the
    limiter's bound, makes no call, and does not charge the breaker."""
    address_key, token_key = db.key(), db.key()
    assert (await db.limiter(token_key, 60).acquire()).granted
    seen, handler = _usps()
    client = _client(handler, db.limiter(address_key, 60, timeout_s=0.5),
                     db.limiter(token_key, 60, timeout_s=0.5))
    loop = asyncio.get_running_loop()
    try:
        async with db.admin.connect() as holder:
            await holder.execute(text(
                "SELECT 1 FROM usps_call_quota WHERE product = :p FOR UPDATE"), {"p": token_key})
            started = loop.time()
            result = await client.standardize("1 Main St", city="Springfield", state="VA")
            took = loop.time() - started
            await holder.rollback()
    finally:
        await client.aclose()
    assert result.failure_kind == uc.FAILURE_QUOTA_UNAVAILABLE
    assert seen == {"token": 0, "address": 0} and took < 3.0
    assert client.token_quota.snapshot()["unavailable_reasons"]["timeout"] == 1
    assert client.circuit.consecutive_failures == 0 and client.circuit.status == "closed"


# -- Retry-After, stored -----------------------------------------------------------------------------------

async def test_a_stored_block_expires_by_the_database_clock(db):
    product = db.key()
    first, second = db.limiter(product, 60), db.limiter(product, 60)
    await first.block(1.2)
    assert (await second.acquire()).state == "retry_after_block"
    await asyncio.sleep(1.4)
    assert (await second.acquire()).granted is True

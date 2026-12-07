"""Aggregate reads over review_records must stay bounded (database-backed).

Each review record stores a full evidence snapshot in `verification_results`.
The summary views only count and label cases, so reading the snapshots costs
memory in proportion to the whole table and blocks the event loop while they
are decoded.

These tests pin three things:
  * peak memory does not follow the size of the stored snapshots;
  * no statement binds an id list longer than one derivation chunk;
  * the slim read derives exactly what the full row derived.
"""
from __future__ import annotations

import hashlib
import os
import tracemalloc
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.database import _normalize_url
from app.tefca_registry import case_assignment as assignment
from app.tefca_registry import models as reg
from app.tefca_registry import qhin_workload
from app.tefca_registry import supervisor_ops as so
from app.tefca_registry.rce import models as m
from app.tefca_registry.rce.field_map import RCE_FIELDS, schema_fingerprint

pytestmark = pytest.mark.asyncio

CASES = 40
SNAPSHOT_BYTES = 500_000          # 20 MB of snapshots in total
PEAK_LIMIT = 8 * 1024 * 1024


@pytest.fixture
async def db_required():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("No database reachable")
    engine = create_async_engine(_normalize_url(url), poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1 FROM review_records LIMIT 1"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"No database reachable: {type(exc).__name__}")
    finally:
        await engine.dispose()


@pytest.fixture
async def rolled_back_db(db_required):
    engine = create_async_engine(
        _normalize_url(os.environ["DATABASE_URL"]), poolclass=NullPool)
    connection = await engine.connect()
    outer = await connection.begin()
    session = AsyncSession(bind=connection,
                           join_transaction_mode="create_savepoint",
                           expire_on_commit=False)
    try:
        yield session
    finally:
        await session.close()
        await outer.rollback()
        await connection.close()
        await engine.dispose()


async def _intake(db):
    intake_id = uuid.uuid4()
    db.add(m.RceSourceIntake(
        id=intake_id, delivery_label="SYNTHETIC-BOUNDS", original_filename="synthetic.csv",
        storage_path="(synthetic)", sha256=hashlib.sha256(intake_id.bytes).hexdigest(),
        file_size_bytes=9, delimiter="|", encoding="utf-8", line_terminator="CRLF",
        headers=list(RCE_FIELDS), schema_fingerprint=schema_fingerprint(list(RCE_FIELDS)),
        record_count=0, received_at=datetime.utcnow(), received_by="SYNTHETIC",
        status="PARSED", source_metadata={"origin": "synthetic test fixture"}))
    await db.flush()
    return intake_id


async def _cases(db, intake_id, count, *, holder=None, extra=None):
    """`count` synthetic cases under one queue source unique to this call."""
    queue = f"SYN-{uuid.uuid4().hex[:12]}"
    ids = []
    for i in range(count):
        review_id = f"REV-S-{uuid.uuid4().hex[:10]}"
        ids.append(review_id)
        db.add(reg.ReviewRecord(
            id=uuid.uuid4(), review_id=review_id, assigned_to_user_id=holder,
            source_record_id=uuid.uuid4(),
            created_at=datetime.utcnow() - timedelta(days=i),
            verification_results={"queue_source": queue,
                                  "source_intake_id": str(intake_id),
                                  **(extra or {})}))
    await db.flush()
    db.expunge_all()
    return queue, ids


async def _inflate(db, queue):
    """Grow each snapshot inside Postgres, so the test process never holds it."""
    await db.execute(text(
        "UPDATE review_records SET verification_results = verification_results || "
        "jsonb_build_object('dimensions', repeat('x', :n)) "
        "WHERE verification_results->>'queue_source' = :q"),
        {"n": SNAPSHOT_BYTES, "q": queue})
    db.expunge_all()


async def _peak(call) -> int:
    tracemalloc.start()
    try:
        await call()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("view", ["dashboard", "qa_workload", "analyst_workload",
                                  "workload_by_analyst", "qhin_rollup"])
async def test_a_summary_view_does_not_load_the_evidence_snapshots(rolled_back_db, view):
    db = rolled_back_db
    intake_id = await _intake(db)
    queue, _ = await _cases(db, intake_id, CASES, holder=uuid.uuid4())
    await _inflate(db, queue)

    calls = {
        "dashboard": lambda: so.dashboard(db, queue_source=queue),
        "qa_workload": lambda: so.qa_workload(db, queue_source=queue),
        "analyst_workload": lambda: so.analyst_workload(db, queue_source=queue),
        "workload_by_analyst": lambda: assignment.workload_by_analyst(db, intake_id=intake_id),
        "qhin_rollup": lambda: qhin_workload.qhin_rollup(db, intake_id),
    }
    peak = await _peak(calls[view])
    assert peak < PEAK_LIMIT, (
        f"{view} peaked at {peak / 1048576:.1f} MB reading "
        f"{CASES * SNAPSHOT_BYTES / 1048576:.0f} MB of stored snapshots")


@pytest.mark.parametrize("view", ["dashboard", "qa_workload", "analyst_workload",
                                  "workload_by_analyst"])
async def test_a_summary_view_binds_ids_one_chunk_at_a_time(rolled_back_db, monkeypatch, view):
    """An id list as long as the table passes the driver's bind limit (32767)
    and derives everything in one uninterrupted pass."""
    db = rolled_back_db
    intake_id = await _intake(db)
    queue, ids = await _cases(db, intake_id, 7, holder=uuid.uuid4())
    calls = {
        "dashboard": lambda: so.dashboard(db, queue_source=queue),
        "qa_workload": lambda: so.qa_workload(db, queue_source=queue),
        "analyst_workload": lambda: so.analyst_workload(db, queue_source=queue),
        "workload_by_analyst": lambda: assignment.workload_by_analyst(db, intake_id=intake_id),
    }
    monkeypatch.setattr(so, "DERIVE_CHUNK", 3, raising=False)
    monkeypatch.setattr(qhin_workload._chunks, "__defaults__", (3,))

    mine = set(ids)
    longest, statements = [0], [0]

    def record(conn, cursor, statement, parameters, context, executemany):
        statements[0] += 1
        values = parameters if isinstance(parameters, (list, tuple)) else ()
        longest[0] = max(longest[0], sum(1 for v in values if v in mine))

    sync_connection = (await db.connection()).sync_connection
    event.listen(sync_connection, "before_cursor_execute", record)
    try:
        await calls[view]()
    finally:
        event.remove(sync_connection, "before_cursor_execute", record)

    assert statements[0] > 0
    assert 0 < longest[0] <= 3, f"{view} bound {longest[0]} review ids in one statement"


async def test_chunked_slim_reads_derive_what_the_full_rows_derived(rolled_back_db, monkeypatch):
    """Every payload key the derivation reads survives the slim read, with its
    JSON type, whatever the chunk boundaries."""
    db = rolled_back_db
    intake_id = await _intake(db)
    queue, ids = await _cases(db, intake_id, 5, holder=uuid.uuid4(), extra={
        "selection_reason": "PRIORITY_REQUEST",
        "target_resolution": "AMBIGUOUS",
        "government_verification_pending": ["EIN"],
        "sample_id": "sample-1",
        "priority_case_id": str(uuid.uuid4()),
        "prior_risk_not_cleared": {"signals": [1, 2]},
        "submitted_values_basis": {"npi": "not submitted"},
        "pending_exclusion_candidate": {"source": "SAM"},
        "dimensions": [{"unused": True}],
    })
    now = datetime.utcnow()
    full = (await db.execute(
        select(reg.ReviewRecord).where(reg.ReviewRecord.review_id.in_(ids))
        .order_by(reg.ReviewRecord.review_id))).scalars().all()
    expected = await so._work_items(db, list(full), now=now,
                                    due_soon_within_hours=None, stale_after_days=None)
    db.expunge_all()

    monkeypatch.setattr(so, "DERIVE_CHUNK", 2, raising=False)
    slim = await so._slim_records(
        db, so._scoped(select(reg.ReviewRecord), queue)
        .order_by(reg.ReviewRecord.review_id))
    actual = [item async for item in so._derived(
        db, slim, now=now, due_soon_within_hours=None, stale_after_days=None)]

    assert actual == expected

    board = await so.dashboard(db, queue_source=queue, now=now)
    assert board["total_cases"] == 5
    assert board["source_limitations"] == {"ENTITY_RESOLUTION": 5,
                                           "GOVERNMENT_VERIFICATION_PENDING": 5}

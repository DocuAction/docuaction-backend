"""The faster operations summaries answer exactly what the slower reads answered
(database-backed).

  * the one-decompression slim read returns what per-key `->` returned;
  * counting without display lookups counts the same;
  * the batched priority list equals one `get_request` per request, and reads
    the review cases once however many requests there are.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.database import _normalize_url
from app.Tefca.models import TEFCAPriorityCase
from app.tefca_registry import audit as reg_audit
from app.tefca_registry import models as reg
from app.tefca_registry import priority_review as pr
from app.tefca_registry import supervisor_ops as so

pytestmark = pytest.mark.asyncio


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


def _record(payload, **extra):
    return reg.ReviewRecord(
        id=uuid.uuid4(), review_id=f"REV-L-{uuid.uuid4().hex[:10]}",
        source_record_id=uuid.uuid4(), created_at=datetime.utcnow() - timedelta(days=1),
        verification_results=payload, **extra)


async def test_the_slim_read_returns_what_per_key_extraction_returned(rolled_back_db):
    db = rolled_back_db
    keys = so._PAYLOAD_KEYS
    payloads = [
        None,
        {},
        {k: None for k in keys},
        {k: f"text {k}" for k in keys},
        {k: {"nested": [1, None, "x", True]} for k in keys},
        {"queue_source": 0, "sample_id": False, "selection_reason": "",
         "dimensions": ["d" * 200] * 400},   # large enough to be stored compressed
        ["not", "an", "object"],
        "a bare string",
    ]
    records = [_record(p) for p in payloads]
    db.add_all(records)
    await db.flush()
    ids = [r.review_id for r in records]
    stmt = (select(reg.ReviewRecord).where(reg.ReviewRecord.review_id.in_(ids))
            .order_by(reg.ReviewRecord.review_id))

    pairs = []
    for key in keys:
        pairs += [key, reg.ReviewRecord.verification_results[key]]
    expected = (await db.execute(stmt.with_only_columns(
        reg.ReviewRecord.review_id,
        func.jsonb_build_object(*pairs, type_=reg.ReviewRecord.verification_results.type)))).all()
    actual = await so._slim_records(db, stmt)

    assert [(r.review_id, r.verification_results) for r in actual] == [tuple(r) for r in expected]
    assert len(actual) == len(payloads)


async def test_counting_without_display_lookups_counts_the_same(rolled_back_db):
    db = rolled_back_db
    records = [_record({"queue_source": "SYN-L", "target_resolution": "AMBIGUOUS",
                        "source_intake_id": str(uuid.uuid4())},
                       assigned_to_user_id=uuid.uuid4()),
               _record({"queue_source": "SYN-L", "selection_reason": "PRIORITY_REQUEST"})]
    db.add_all(records)
    await db.flush()
    options = dict(now=datetime.utcnow(), due_soon_within_hours=None, stale_after_days=1.0)
    full = await so._work_items(db, records, **options)
    bare = await so._work_items(db, records, labels=False, **options)
    counted = ("review_id", "queue_source", "state", "deadline_status", "attention",
               "work_reasons", "limitations", "reportable")
    assert [{k: i[k] for k in counted} for i in bare] == [{k: i[k] for k in counted} for i in full]


async def _requests(db, count):
    """`count` priority requests: with a case, received only, and neither."""
    cases = []
    for i in range(count):
        case = TEFCAPriorityCase(
            case_id=uuid.uuid4(), cor_reference=f"SYN-COR-{i}", assigned_by="cor@synthetic.test",
            assigned_date=datetime.utcnow() + timedelta(days=3650, minutes=i),
            issue_description="Synthetic request.")
        db.add(case)
        cases.append(case)
        if i % 3 == 0:
            db.add(_record({"priority_case_id": str(case.case_id), "queue_source": so.QUEUE_PRIORITY}))
        elif i % 3 == 1:
            reg_audit.record(db, pr.ACT_RECEIVED,
                             metadata={"priority_case_id": str(case.case_id)})
    await db.flush()
    return cases


async def test_the_batched_priority_list_equals_one_lookup_per_request(rolled_back_db):
    db = rolled_back_db
    cases = await _requests(db, 6)
    for case in cases[:2]:      # one withdrawn with a case, one received only
        reg_audit.record(db, pr.ACT_WITHDRAWN, metadata={
            "priority_case_id": str(case.case_id), "withdrawn_at": "2026-12-01T00:00:00"})
    await db.flush()
    mine = {str(c.case_id) for c in cases}

    reads = []

    def record(conn, cursor, statement, parameters, context, executemany):
        # The unindexed search inside the snapshot, not a lookup by review id.
        if "verification_results ->>" in statement.partition("WHERE")[2]:
            reads.append(statement)

    sync_connection = (await db.connection()).sync_connection
    event.listen(sync_connection, "before_cursor_execute", record)
    try:
        listed = await pr.open_requests(db, limit=6, include_withdrawn=True)
    finally:
        event.remove(sync_connection, "before_cursor_execute", record)

    expected = [await pr.get_request(db, c.case_id)
                for c in sorted(cases, key=lambda c: c.assigned_date, reverse=True)
                if cases.index(c) % 3 != 2]
    assert [i for i in listed if i["priority_case_id"] in mine] == expected
    assert len(reads) == 1, f"snapshots searched {len(reads)} times for 6 requests"


async def test_two_records_for_one_request_resolve_to_the_first_created_everywhere(rolled_back_db):
    db = rolled_back_db
    case = (await _requests(db, 1))[0]                  # already has one case
    first = await pr._review_for(db, case.case_id)
    # Inserted later but created earlier, so table order and creation order differ.
    older = _record({"priority_case_id": str(case.case_id), "queue_source": so.QUEUE_PRIORITY})
    older.created_at = first.created_at - timedelta(days=1)
    db.add(older)
    await db.flush()

    listed = [i for i in await pr.open_requests(db, limit=1, include_withdrawn=True)
              if i["priority_case_id"] == str(case.case_id)]
    assert (await pr._review_for(db, case.case_id)).review_id == older.review_id
    assert (await pr.get_request(db, case.case_id))["review_id"] == older.review_id
    assert [i["review_id"] for i in listed] == [older.review_id]


async def test_the_audit_read_is_limited_to_the_requested_cases_and_takes_the_earliest(rolled_back_db):
    db = rolled_back_db
    wanted, other = str(uuid.uuid4()), str(uuid.uuid4())
    for case_id, stamp, days in ((wanted, "later", 1), (wanted, "earlier", 2), (other, "x", 1)):
        db.add(reg.TefcaRegAuditLog(
            action=pr.ACT_WITHDRAWN, created_at=datetime.utcnow() - timedelta(days=days),
            metadata_={"priority_case_id": case_id, "withdrawn_at": stamp}))
    await db.flush()

    found = await pr._audit_by_case(db, pr.ACT_WITHDRAWN, [uuid.UUID(wanted)])
    assert list(found) == [wanted]
    assert found[wanted]["withdrawn_at"] == "earlier"
    assert await pr._withdrawn_at(db, wanted) == "earlier"


async def test_a_second_target_resolution_waits_for_the_first(rolled_back_db):
    db = rolled_back_db
    case = (await _requests(db, 3))[2]                  # no review case yet
    engine = create_async_engine(
        _normalize_url(os.environ["DATABASE_URL"]), poolclass=NullPool)
    try:
        async with engine.connect() as first_resolver:
            await first_resolver.execute(
                text("select pg_advisory_xact_lock(hashtext(:k))"),
                {"k": f"priority-case:{case.case_id}"})
            await db.execute(text("set local lock_timeout = '300ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                await pr.resolve_target_manually(
                    db, case.case_id, entity_id=uuid.uuid4(),
                    rationale="Synthetic rationale for the test.", actor="a@synthetic.test")
    finally:
        await engine.dispose()

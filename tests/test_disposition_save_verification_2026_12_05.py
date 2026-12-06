"""Disposition Save verification on the isolated database (2026-12-05, overnight Agent 4).

Fills the gaps left by tests/test_deferred_disposition_processing_2026_11_18.py and
tests/test_refused_correction_leaves_no_decision_2026_11_19.py, through the REAL route with SYNTHETIC rows:

  * Corrected Value blank ("" and whitespace) and absent on CORRECT: refused 422 and NOTHING recorded
    (no follow-up row, no disposition event, no correction, finding unchanged);
  * a whitespace-only reason: refused 422, nothing recorded;
  * Corrected Value populated: 202 acknowledgement (QUEUED, not "completed"), deferred completion with a
    completed_at timestamp no earlier than the acknowledgement, and EXACTLY ONE correctly attributed
    ANALYST_DISPOSITION history entry for the record;
  * duplicate submission: two CONCURRENT identical submissions record one decision;
  * failure then authorised retry: completes once, history still has one entry;
  * name-only SAM screening with its record-scoped store absent: the REAL `to_regclass` probe (not a
    monkeypatched one) answers HTTP 409 NAME_ONLY_STORE_NOT_APPLIED and writes nothing.

Timings: when DISPOSITION_TIMINGS_OUT names a file, each measured step's wall time is appended there as
JSON lines (local evidence only; nothing in the assertions depends on timing).
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime

import pytest
import support_delivery_api as support
from support_delivery_api import cleanup, headers_for, run, user_for

pytestmark = pytest.mark.usefixtures("db_required")

BASE = "/api/tefca/rce"
FLAG = "ENABLE_DEFERRED_DISPOSITION_PROCESSING"


def _timing(step: str, seconds: float, **extra) -> None:
    out = os.environ.get("DISPOSITION_TIMINGS_OUT")
    if not out:
        return
    with open(out, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"step": step, "seconds": round(seconds, 4), **extra}) + "\n")


def _valid_npi(seed: int) -> str:
    body = f"1{seed % 10**8:08d}"
    digits = [int(c) for c in "80840" + body]
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return body + str((10 - total % 10) % 10)


_SEQ = [int(uuid.uuid4().int % 10**7)]


def next_npi() -> str:
    _SEQ[0] += 1
    return _valid_npi(_SEQ[0])


def fresh_delivery(issues: int = 3):
    support.TAG = uuid.uuid4().hex[:8]
    return support.seed_delivery(state="SUCCEEDED", issues=issues)


@pytest.fixture(scope="module", autouse=True)
def _module_cleanup():
    yield

    async def _drop_followups():
        from sqlalchemy import text

        from app.core.database import async_session_maker

        async with async_session_maker() as db:
            await db.execute(
                text("DELETE FROM rce_disposition_followups WHERE intake_id::text = ANY(:i)"),
                {"i": list(support._SEEDED["intakes"]) or [None]},
            )
            await db.commit()

    run(_drop_followups())
    cleanup()


@pytest.fixture
def deferred(monkeypatch):
    monkeypatch.setenv(FLAG, "true")
    from app.tefca_registry.rce import disposition_followups as followups

    monkeypatch.setattr(followups, "_stage_hook", None)
    run(followups.drain_all())
    yield followups
    followups._stage_hook = None
    run(followups.drain_all())


def post(client, issue_id, body, *, role="reviewer", key=None):
    headers = headers_for(role, {"Idempotency-Key": key} if key else None)
    t0 = time.perf_counter()
    r = client.post(f"{BASE}/issues/{issue_id}/dispositions", json=body, headers=headers)
    return r, time.perf_counter() - t0


async def _record_facts(issue_id):
    from sqlalchemy import func, select, text

    from app.core.database import async_session_maker
    from app.tefca_registry.rce import dispositions as disp
    from app.tefca_registry.rce import models as m

    async with async_session_maker() as db:
        issue = await db.get(m.RceIssue, uuid.UUID(issue_id))
        history = await disp.history_for_record(db, issue.source_record_id)
        followups = int(
            (
                await db.execute(
                    text("SELECT count(*) FROM rce_disposition_followups WHERE issue_id = CAST(:i AS uuid)"),
                    {"i": issue_id},
                )
            ).scalar()
            or 0
        )
        corrections = int(
            (
                await db.execute(
                    text(
                        "SELECT count(*) FROM rce_correction_details WHERE curated_record_id IN "
                        "(SELECT id FROM rce_curated_records WHERE source_record_id = CAST(:r AS uuid))"
                    ),
                    {"r": str(issue.source_record_id)},
                )
            ).scalar()
            or 0
        )
        curated = (
            await db.execute(
                select(m.RceCuratedRecord).where(m.RceCuratedRecord.source_record_id == issue.source_record_id)
            )
        ).scalar_one()
        audit = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(text("tefca_reg_audit_log"))
                    .where(text("action = 'analyst_disposition' AND metadata->>'issue_id' = :i"))
                    .params(i=issue_id)
                )
            ).scalar()
            or 0
        )
        return {
            "resolution": issue.resolution,
            "events": [(e["disposition"], e["reason_code"], e["actor_type"], e["actor"]) for e in history],
            "followups": followups,
            "corrections": corrections,
            "record_status": curated.record_status,
            "curated_npi": curated.npi,
            "audit_rows": audit,
        }


def record_facts(issue_id):
    return run(_record_facts(issue_id))


def _analyst_events(facts):
    return [e for e in facts["events"] if e[1] == "ANALYST_DISPOSITION"]


# -- Corrected Value blank / absent, reason blank: refused, nothing recorded ---------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"decision": "CORRECT", "reason": "synthetic check", "corrected_value": ""},
        {"decision": "CORRECT", "reason": "synthetic check", "corrected_value": "   "},
        {"decision": "CORRECT", "reason": "synthetic check"},
        {"decision": "CORRECT", "reason": "   ", "corrected_value": "1234567893"},
        {"decision": "CORRECT", "reason": "", "corrected_value": "1234567893"},
        {"decision": "ACCEPT", "reason": "   "},
    ],
    ids=[
        "correct-blank-value",
        "correct-whitespace-value",
        "correct-absent-value",
        "whitespace-reason",
        "empty-reason",
        "accept-whitespace-reason",
    ],
)
def test_a_refused_save_records_nothing(client, deferred, body):
    d = fresh_delivery()
    issue_id = d["issue_ids"][0]
    before = record_facts(issue_id)
    r, secs = post(client, issue_id, body)
    _timing("refused_validation", secs, case=json.dumps(body, sort_keys=True), status=r.status_code)
    assert r.status_code == 422, r.text
    after = record_facts(issue_id)
    assert after == before
    assert after["followups"] == 0 and after["corrections"] == 0 and after["audit_rows"] == 0
    assert after["record_status"] == "HELD"


# -- Corrected Value populated: acknowledgement, deferred completion, one attributed history entry -----------


def test_a_populated_save_is_acknowledged_completed_and_recorded_once(client, deferred):
    d = fresh_delivery()
    issue_id = d["issue_ids"][0]
    value = next_npi()
    before = record_facts(issue_id)
    assert _analyst_events(before) == []

    t_ack = datetime.utcnow()
    r, ack_secs = post(client, issue_id, {"decision": "CORRECT", "reason": "synthetic check", "corrected_value": value})
    _timing("save_acknowledgement_deferred", ack_secs, status=r.status_code)
    assert r.status_code == 202, r.text
    processing = r.json()["processing"]
    assert processing["state"] == "QUEUED" and processing["pending"] is True
    assert processing["completed_at"] is None
    assert "complete" not in processing["message"].lower() or "not" in processing["message"].lower()
    mid = record_facts(issue_id)
    assert mid["record_status"] == "CORRECTED" and mid["corrections"] == 1 and mid["audit_rows"] == 1

    t0 = time.perf_counter()
    results = run(deferred.drain_all())
    _timing("deferred_completion_worker", time.perf_counter() - t0, outcomes=[x["outcome"] for x in results])
    assert [x["outcome"] for x in results] == ["COMPLETED"]

    t0 = time.perf_counter()
    status = client.get(processing["status_url"], headers=headers_for("reviewer"))
    _timing("status_poll", time.perf_counter() - t0, status=status.status_code)
    done = status.json()["processing"]
    assert done["state"] == "COMPLETED" and done["pending"] is False
    assert done["completed_at"] is not None
    completed = datetime.fromisoformat(done["completed_at"].replace("Z", "+00:00")).replace(tzinfo=None)
    queued = datetime.fromisoformat(done["queued_at"].replace("Z", "+00:00")).replace(tzinfo=None)
    assert completed >= queued
    # clock skew between this process and the DB server is not under test; allow a generous window
    assert (completed - t_ack).total_seconds() > -60

    after = record_facts(issue_id)
    events = _analyst_events(after)
    assert len(events) == 1, after["events"]
    assert events[0][2] == "HUMAN" and events[0][3] == user_for("reviewer")["email"]
    assert after["corrections"] == 1 and after["followups"] == 1 and after["audit_rows"] == 1
    assert after["curated_npi"] == value


def test_a_synchronous_populated_save_timing_and_single_history_entry(client, monkeypatch):
    """Flag OFF (the synchronous path): the same single attributed history entry, measured end to end."""
    monkeypatch.setenv(FLAG, "false")
    d = fresh_delivery()
    issue_id = d["issue_ids"][0]
    r, secs = post(client, issue_id, {"decision": "CORRECT", "reason": "synthetic check", "corrected_value": next_npi()})
    _timing("save_synchronous_end_to_end", secs, status=r.status_code)
    assert r.status_code == 200, r.text
    after = record_facts(issue_id)
    events = _analyst_events(after)
    assert len(events) == 1 and events[0][3] == user_for("reviewer")["email"]
    assert after["corrections"] == 1 and after["audit_rows"] == 1


# -- duplicate submission: concurrent identical requests ------------------------------------------------------


@pytest.mark.parametrize("with_key", [True, False], ids=["same-idempotency-key", "no-key"])
def test_two_concurrent_identical_submissions_record_one_decision(client, deferred, with_key):
    d = fresh_delivery()
    issue_id = d["issue_ids"][0]
    value = next_npi()
    key = uuid.uuid4().hex if with_key else None
    body = {"decision": "CORRECT", "reason": "synthetic check", "corrected_value": value}
    headers_for("reviewer")  # create the user before the threads start
    barrier = threading.Barrier(2)
    results = []

    def go():
        barrier.wait()
        results.append(post(client, issue_id, body, key=key))

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    codes = sorted(r.status_code for r, _ in results)
    for r, secs in results:
        _timing("concurrent_duplicate", secs, with_key=with_key, status=r.status_code)
    # exactly one acceptance; the other is either a replay of it (same key) or a refusal
    accepted = [r for r, _ in results if r.status_code == 202 and not r.json().get("replayed")]
    assert len(accepted) == 1, [(r.status_code, r.text[:200]) for r, _ in results]
    assert all(c in (202, 409) for c in codes), codes
    run(deferred.drain_all())
    after = record_facts(issue_id)
    assert len(_analyst_events(after)) == 1
    assert after["corrections"] == 1 and after["followups"] == 1 and after["audit_rows"] == 1


# -- failure and authorised retry ----------------------------------------------------------------------------


def test_a_failed_processing_is_retried_once_and_history_has_one_entry(client, deferred, monkeypatch):
    d = fresh_delivery()
    issue_id = d["issue_ids"][0]
    r, _ = post(client, issue_id, {"decision": "CORRECT", "reason": "synthetic check", "corrected_value": next_npi()})
    assert r.status_code == 202, r.text
    pid = r.json()["processing"]["id"]

    async def always_fail(stage):
        if stage == "PROMOTION":
            raise RuntimeError("synthetic outage")

    monkeypatch.setattr(deferred, "_stage_hook", always_fail)
    for _ in range(deferred.MAX_ATTEMPTS):
        run(deferred.process_next())
    failed = client.get(f"{BASE}/disposition-processing/{pid}", headers=headers_for("reviewer")).json()
    assert failed["processing"]["state"] == "FAILED" and failed["processing"]["can_retry"] is True
    assert failed["processing"]["completed_at"] is None

    monkeypatch.setattr(deferred, "_stage_hook", None)
    t0 = time.perf_counter()
    retried = client.post(f"{BASE}/disposition-processing/{pid}/retry", headers=headers_for("reviewer"))
    _timing("retry_acknowledgement", time.perf_counter() - t0, status=retried.status_code)
    assert retried.status_code == 202, retried.text
    t0 = time.perf_counter()
    assert [x["outcome"] for x in run(deferred.drain_all())] == ["COMPLETED"]
    _timing("retry_completion_worker", time.perf_counter() - t0)
    done = client.get(f"{BASE}/disposition-processing/{pid}", headers=headers_for("reviewer")).json()
    assert done["processing"]["state"] == "COMPLETED" and done["processing"]["completed_at"]
    after = record_facts(issue_id)
    assert len(_analyst_events(after)) == 1 and after["corrections"] == 1 and after["audit_rows"] == 1


# -- name-only screening with the record-scoped store absent ---------------------------------------------------


async def test_name_only_screening_without_its_store_is_409_through_the_real_probe(monkeypatch):
    """`_assert_name_only_store` is NOT patched: the table is renamed inside a transaction that is rolled back,
    so `to_regclass('public.rce_record_sam_screenings')` really is NULL, and the route maps the refusal to 409."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core.database import _normalize_url
    from app.tefca_registry.rce import automated_verification as av
    from app.tefca_registry.rce import delivery_routes as routes
    from rce_traceability_support import make_rows, seed_intake

    monkeypatch.setenv("ENABLE_SAM_EXTRACT_SCREENING", "true")
    monkeypatch.setattr(av, "pinned_edition_problem", AsyncMock(return_value=None))

    engine = create_async_engine(_normalize_url(os.environ["DATABASE_URL"]), poolclass=NullPool)
    conn = await engine.connect()
    outer = await conn.begin()
    db = AsyncSession(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)
    try:
        intake_id, _ = await seed_intake(db, make_rows(1), with_job=False)
        await db.execute(text("ALTER TABLE rce_record_sam_screenings RENAME TO rce_record_sam_screenings_hidden"))
        assert (await db.execute(text("SELECT to_regclass('public.rce_record_sam_screenings')"))).scalar() is None
        audits_before = (await db.execute(text("SELECT count(*) FROM tefca_reg_audit_log"))).scalar()
        user = SimpleNamespace(id=None, email="pm@example.test", role="program_manager")
        with pytest.raises(HTTPException) as exc:
            await routes.run_verification_coverage(
                str(intake_id), request=SimpleNamespace(headers={}, client=None, url=None),
                batch_size=10, scope=av.SCOPE_SAM_EXTRACT_EDITION, after_entity_id=None,
                edition_sha256="a" * 64, name_only_submitted=True, db=db, user=user)
        assert exc.value.status_code == 409
        assert str(exc.value.detail).startswith("NAME_ONLY_STORE_NOT_APPLIED")
        assert (await db.execute(text("SELECT count(*) FROM tefca_reg_audit_log"))).scalar() == audits_before

        # and with the store present the same probe passes
        await db.execute(text("ALTER TABLE rce_record_sam_screenings_hidden RENAME TO rce_record_sam_screenings"))
        await av._assert_name_only_store(db)
    finally:
        await db.close()
        await outer.rollback()
        await conn.close()
        await engine.dispose()

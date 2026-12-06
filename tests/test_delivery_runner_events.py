"""The delivery runner writes the durable timeline, the snapshot and the status.

Runs the recoverable stages (`_run_after_area1`) against a seeded synthetic
intake, and the Area 1 failure path (`run_delivery_job` with a missing preserved
file) so that FAILED is persisted rather than merely returned.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select

from app.core import request_context
from app.tefca_registry.rce import delivery_jobs as jobs
from app.tefca_registry.rce import delivery_runner, dispositions as disp
from app.tefca_registry.rce import reconciliation, stage_events
from app.tefca_registry.rce import traceability_models as tm
from app.tefca_registry.rce.delivery_job_model import RceDeliveryJob
from rce_traceability_support import (  # noqa: F401
    NPI_REGISTERED, NPI_VALID_OTHER, SYN, make_rows, rolled_back_db, seed_entity,
    seed_intake,
)


async def _run_recoverable(db, job, intake_id, n):
    received = {"intake_id": str(intake_id), "record_count": n, "records_stored": n,
                "parse_ok": n, "parse_malformed": 0, "schema_drift": False,
                "every_line_stored": True}
    detail = {}
    # The harness skips Area 1 (the intake is seeded); write the two events the
    # real runner writes there so the stage set is the production one.
    with request_context.bind(job_id=job.id, attempt=1):
        for stage in ("SCHEMA_VALIDATION", "PARSING"):
            await stage_events.record_instant(db, job.id, stage, intake_id=intake_id,
                                              input_count=n, output_count=n)
        state = await delivery_runner._run_after_area1(db, job, detail, intake_id,
                                                       received, SYN)
    return state, detail


async def test_a_clean_delivery_writes_every_stage_event_and_is_ready(rolled_back_db):
    db = rolled_back_db
    rows = make_rows(3, arc="9.99.777.61")
    intake_id, job = await seed_intake(db, rows)

    state, detail = await _run_recoverable(db, job, intake_id, 3)
    assert state == RceDeliveryJob.STATE_SUCCEEDED

    await db.refresh(job)
    assert job.state == RceDeliveryJob.STATE_SUCCEEDED
    assert job.stage == RceDeliveryJob.STAGE_READY
    assert job.reconciliation_passed is True
    assert job.active_marker is None
    # stage_detail is still written for backward compatibility.
    assert job.stage_detail["PROMOTION"]["entities_created"] == 3
    assert job.stage_detail["RECONCILIATION"]["passed"] is True
    assert job.stage_detail["RECONCILIATION"]["snapshot_id"]
    assert job.stage_detail["CURATION"]["review_bridge"]["completed"] is True

    events = await stage_events.timeline(db, job.id)
    stages = [e["stage"] for e in events]
    # PROMOTION is opened before pass 1; MATCHING and RELATIONSHIPS are recorded
    # as instants from its counts once it returns, so they start after it.
    assert stages == ["SCHEMA_VALIDATION", "PARSING", "QUALITY", "CURATION", "PROMOTION",
                      "MATCHING", "RELATIONSHIPS", "VERIFICATION_READINESS",
                      "RECONCILIATION", "READY_FOR_REVIEW"], stages
    assert all(e["status"] == "COMPLETED" for e in events)
    assert all(e["intake_id"] == str(intake_id) for e in events)
    assert all(e["correlation_id"] == str(job.id) for e in events)
    by_stage = {e["stage"]: e for e in events}
    assert by_stage["QUALITY"]["output_count"] == 3
    assert by_stage["CURATION"]["output_count"] == 3
    assert by_stage["PROMOTION"]["output_count"] == 3
    assert by_stage["PROMOTION"]["detail"]["dispositions"]["CREATED"] == 3
    assert by_stage["RELATIONSHIPS"]["output_count"] == 3
    assert by_stage["RECONCILIATION"]["detail"]["passed"] is True
    assert by_stage["RECONCILIATION"]["output_count"] == 3
    assert by_stage["READY_FOR_REVIEW"]["detail"]["snapshot_id"]

    snapshot = await reconciliation.latest_snapshot(db, job.id)
    assert snapshot is not None and snapshot.passed and snapshot.trigger == "PIPELINE"
    assert snapshot.sequence == 1 and snapshot.created == 3
    assert str(snapshot.id) == by_stage["READY_FOR_REVIEW"]["detail"]["snapshot_id"]

    status = await jobs.status_for_job(db, job)
    assert status["processing_outcome"]["code"] == "COMPLETED_CLEAN", status
    assert status["review_state"]["code"] == "READY_FOR_ANALYST_REVIEW"
    assert status["inputs"]["records_without_disposition"] == 0
    assert job.to_dict()["stage"] == "READY_FOR_REVIEW"


async def test_a_delivery_with_a_conflict_completes_with_exceptions(rolled_back_db):
    db = rolled_back_db
    rows = make_rows(2, arc="9.99.777.62")
    rows[0]["NPI"] = NPI_VALID_OTHER
    await seed_entity(db, oid=rows[0]["id"], name=rows[0]["name"], npi=NPI_REGISTERED)
    intake_id, job = await seed_intake(db, rows)

    state, detail = await _run_recoverable(db, job, intake_id, 2)
    assert state == RceDeliveryJob.STATE_SUCCEEDED
    await db.refresh(job)
    assert job.reconciliation_passed is True, detail["RECONCILIATION"]
    assert job.stage == RceDeliveryJob.STAGE_READY

    events = {e["stage"]: e for e in await stage_events.timeline(db, job.id)}
    assert events["MATCHING"]["detail"]["conflicts_raised"] == 1
    assert events["PROMOTION"]["held_count"] == 1
    assert events["PROMOTION"]["detail"]["review_bridge"]["cases_created"] == 1, \
        "the conflict entered the work queue from the post-promotion bridge"
    counts = await disp.counts_for_intake(db, intake_id)
    assert counts["HELD"] == 1 and counts["CREATED"] == 1

    status = await jobs.status_for_job(db, job)
    assert status["processing_outcome"]["code"] == "COMPLETED_WITH_EXCEPTIONS"
    failed = {b["criterion"] for b in status["processing_outcome"]["basis"] if not b["held"]}
    assert failed == {"no_unresolved_findings", "no_held_records", "no_unresolved_conflicts"}
    assert status["review_state"]["code"] == "READY_FOR_ANALYST_REVIEW"
    assert status["inputs"]["review_counts"]["open"] == 1


async def test_a_stage_failure_closes_the_event_failed_and_fails_the_job(
        rolled_back_db, monkeypatch):
    db = rolled_back_db
    rows = make_rows(1, arc="9.99.777.63")
    intake_id, job = await seed_intake(db, rows)

    async def boom(db_, intake_id_, actor):
        raise RuntimeError("synthetic curation failure")

    monkeypatch.setattr(delivery_runner, "_stage_curation", boom)
    state, detail = await _run_recoverable(db, job, intake_id, 1)
    assert state == RceDeliveryJob.STATE_FAILED

    await db.refresh(job)
    assert job.state == RceDeliveryJob.STATE_FAILED
    assert "CURATION did not complete: RuntimeError" in job.error_reason
    events = await stage_events.timeline(db, job.id)
    by_stage = {e["stage"]: e for e in events}
    assert by_stage["QUALITY"]["status"] == "COMPLETED"
    assert by_stage["CURATION"]["status"] == "FAILED"
    assert by_stage["CURATION"]["failure_class"] == "RuntimeError"
    assert "RECONCILIATION" in by_stage, "reconciliation still runs after a stage error"
    assert "READY_FOR_REVIEW" not in by_stage
    assert "PROMOTION" not in by_stage, "later stages do not run on an un-curated delivery"
    summary = stage_events.summarise(events)
    assert summary["failed_stage"] == "CURATION"
    status = await jobs.status_for_job(db, job)
    assert status["processing_outcome"]["code"] == "FAILED"
    assert status["processing_outcome"]["failed_stage"] == "CURATION"
    assert status["review_state"]["code"] == "NOT_READY"


async def test_reconciliation_not_passing_leaves_the_stage_at_reconciliation(
        rolled_back_db, monkeypatch):
    db = rolled_back_db
    rows = make_rows(1, arc="9.99.777.64")
    intake_id, job = await seed_intake(db, rows)

    real = delivery_runner._stage_reconciliation

    async def not_passing(db_, intake_id_):
        summary, full = await real(db_, intake_id_)
        full = dict(full)
        full["passed"] = False
        full["checks"] = list(full["checks"]) + [
            {"check": "synthetic failing check", "passed": False, "detail": "x"}]
        full["failed_checks"] = [c for c in full["checks"] if not c["passed"]]
        summary = dict(summary, passed=False)
        return summary, full

    monkeypatch.setattr(delivery_runner, "_stage_reconciliation", not_passing)
    state, detail = await _run_recoverable(db, job, intake_id, 1)
    assert state == RceDeliveryJob.STATE_SUCCEEDED
    await db.refresh(job)
    assert job.reconciliation_passed is False
    assert job.stage == RceDeliveryJob.STAGE_RECONCILIATION, \
        "READY_FOR_REVIEW is written only when reconciliation passed"
    stages = [e["stage"] for e in await stage_events.timeline(db, job.id)]
    assert "READY_FOR_REVIEW" not in stages
    snapshot = await reconciliation.latest_snapshot(db, job.id)
    assert snapshot.passed is False and "synthetic failing check" in snapshot.failure_reason
    status = await jobs.status_for_job(db, job)
    assert status["processing_outcome"]["code"] == "PARTIALLY_PROCESSED"
    assert status["review_state"]["code"] == "NOT_READY"


async def test_area1_failure_persists_failed_with_both_events(rolled_back_db, tmp_path):
    db = rolled_back_db
    missing = tmp_path / "does-not-exist.txt"
    job = RceDeliveryJob(
        id=uuid.uuid4(), identity=uuid.uuid4().hex, delivery_label=f"{SYN}-MISSING",
        original_filename="missing.txt", storage_path=str(missing), sha256="0" * 64,
        file_size_bytes=1, state=RceDeliveryJob.STATE_RUNNING,
        stage=RceDeliveryJob.STAGE_PARSING, active_marker=True, registered_by=SYN,
        created_at=datetime.utcnow(), started_at=datetime.utcnow(),
        heartbeat_at=datetime.utcnow(), attempt_count=1, stage_detail={})
    db.add(job)
    await db.commit()

    state = await delivery_runner.run_delivery_job(db, job)
    assert state == RceDeliveryJob.STATE_FAILED
    await db.refresh(job)
    assert job.state == RceDeliveryJob.STATE_FAILED
    assert job.error_reason.startswith("PARSING did not complete: FileNotFoundError")
    assert job.active_marker is None
    events = {e["stage"]: e for e in await stage_events.timeline(db, job.id)}
    assert set(events) == {"SCHEMA_VALIDATION", "PARSING"}
    assert all(e["status"] == "FAILED" for e in events.values())
    assert all(e["correlation_id"] == str(job.id) for e in events.values())
    assert events["PARSING"]["failure_class"] == "FileNotFoundError"


async def test_runner_exception_path_persists_failed(rolled_back_db, monkeypatch):
    """The outer guard must write FAILED, not just return it."""
    db = rolled_back_db
    rows = make_rows(1, arc="9.99.777.65")
    intake_id, job = await seed_intake(db, rows)

    async def explode(db_, job_, detail_):
        raise RuntimeError("runner blew up before any stage")

    monkeypatch.setattr(delivery_runner, "_run_stages", explode)
    state = await delivery_runner.run_delivery_job(db, job)
    assert state == RceDeliveryJob.STATE_FAILED
    await db.refresh(job)
    assert job.state == RceDeliveryJob.STATE_FAILED
    assert "RUNNER did not complete: RuntimeError" in job.error_reason


# ── receipt timestamps normalised to UTC at registration (2026-12-06) ────────
# Database-backed half of tests/test_receipt_timestamp_utc_2026_12_06.py. The
# registration route's function is called with a rolled-back session; the upload
# scan and the file write are replaced, everything else (the job INSERT that
# used to fail on an offset value, the audit row) is real.

class _ReceiptUpload:
    def __init__(self, raw, filename="synthetic-receipt.csv"):
        self._raw, self.filename = raw, filename

    async def read(self):
        return self._raw


def _receipt_bytes(tag):
    return f"id|name\r\n{uuid.uuid4()}|{SYN} receipt {tag}\r\n".encode()


async def _register_with_receipt(db, monkeypatch, raw, received_date, *, preserved=None,
                                 label=None):
    from types import SimpleNamespace

    from fastapi import Response

    import app.api.routes as api_routes
    from app.tefca_registry.rce import delivery_routes, intake

    async def no_scan(*args, **kwargs):
        return None

    def no_write(raw_bytes, sha256, filename):
        if preserved is not None:
            preserved.append(sha256)
        return "(synthetic)"

    monkeypatch.setattr(api_routes, "_scan_upload_or_reject", no_scan)
    monkeypatch.setattr(intake, "preserve_original", no_write)
    request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
    user = SimpleNamespace(id=None, email="pm@test.local", role="program_manager")
    return await delivery_routes.register_official_delivery(
        request=request, response=Response(), file=_ReceiptUpload(raw),
        delivery_period=label or f"{SYN}-RECEIPT", source="ONC/RCE",
        received_date=received_date, government_reference=None, notes=None,
        delimiter="pipe",
        # Integration (release candidate 2026-12-06): the route also takes the
        # two snapshot-date form fields. Called directly (no FastAPI in
        # between) they must be passed, or their Form(...) defaults arrive.
        snapshot_date=None, snapshot_date_basis=None, db=db, user=user)


async def _receipt_audit_rows(db, job_id):
    from app.tefca_registry import models as reg
    rows = (await db.execute(
        select(reg.TefcaRegAuditLog)
        .where(reg.TefcaRegAuditLog.action == "rce_official_delivery_registered")
        .order_by(reg.TefcaRegAuditLog.created_at))).scalars().all()
    return [r for r in rows if (r.metadata_ or {}).get("job_id") == str(job_id)]


_MAIN_AUDIT_KEYS = ["correlation_id", "delivery_period", "file_size_bytes",
                    "government_reference", "job_id", "original_filename", "sha256", "source"]


import pytest as _pytest  # noqa: E402 - local to this section


@_pytest.mark.parametrize("submitted,stored,received_on", [
    # west of UTC, late evening: the next calendar day in UTC
    ("2026-12-03T23:30:00-05:00", datetime(2026, 12, 4, 4, 30), "2026-12-04"),
    # east of UTC, just after midnight: the previous calendar day in UTC
    ("2026-12-04T02:00:00+05:30", datetime(2026, 12, 3, 20, 30), "2026-12-03"),
    ("2026-12-04T04:30:00Z", datetime(2026, 12, 4, 4, 30), "2026-12-04"),
])
async def test_a_receipt_timestamp_with_an_offset_is_stored_as_utc_with_its_evidence(
        rolled_back_db, monkeypatch, submitted, stored, received_on):
    from app.tefca_registry.rce import receipt_time as rt

    db = rolled_back_db
    out = await _register_with_receipt(db, monkeypatch, _receipt_bytes(submitted), submitted)
    job = await db.get(RceDeliveryJob, uuid.UUID(out["job"]["job_id"]))
    await db.refresh(job)
    assert job.received_date == stored                      # the column, read back
    assert out["job"]["received_on"] == received_on
    assert out["job"]["received_date"] == stored.isoformat() + "+00:00"
    evidence = {
        "received_date_submitted": submitted,
        "received_date_stored": stored.isoformat(),
        "received_date_had_offset": True,
        "received_date_normalisation": "converted_to_utc",
        "received_date_utc": stored.isoformat() + "+00:00",
    }
    assert job.stage_detail == {rt.STAGE_DETAIL_KEY: evidence}
    assert out["job"]["stage_detail"][rt.STAGE_DETAIL_KEY] == evidence   # through to_dict
    assert job.identity == jobs.job_identity(sha256=job.sha256,
                                             delivery_label=job.delivery_label,
                                             received_date=stored)
    (audit,) = await _receipt_audit_rows(db, job.id)
    assert {k: v for k, v in audit.metadata_.items() if k.startswith("received_date")} == evidence
    assert sorted(k for k in audit.metadata_ if not k.startswith("received_date")) == \
        _MAIN_AUDIT_KEYS


@_pytest.mark.parametrize("submitted", ["2026-09-01", "2026-09-01T10:15:00"])
async def test_a_receipt_timestamp_without_an_offset_is_stored_as_written(
        rolled_back_db, monkeypatch, submitted):
    from app.tefca_registry.rce import receipt_time as rt

    db = rolled_back_db
    as_main_stored = datetime.fromisoformat(submitted)
    out = await _register_with_receipt(db, monkeypatch, _receipt_bytes(submitted), submitted)
    job = await db.get(RceDeliveryJob, uuid.UUID(out["job"]["job_id"]))
    await db.refresh(job)
    assert job.received_date == as_main_stored
    assert out["job"]["received_on"] == "2026-09-01"
    assert job.identity == jobs.job_identity(sha256=job.sha256,
                                             delivery_label=job.delivery_label,
                                             received_date=as_main_stored)
    evidence = {"received_date_submitted": submitted,
                "received_date_stored": as_main_stored.isoformat(),
                "received_date_had_offset": False,
                "received_date_normalisation": "none_no_offset_submitted"}
    assert job.stage_detail == {rt.STAGE_DETAIL_KEY: evidence}
    (audit,) = await _receipt_audit_rows(db, job.id)
    assert {k: v for k, v in audit.metadata_.items() if k.startswith("received_date")} == evidence
    # every key the row had before is still there, with nothing else added
    assert sorted(k for k in audit.metadata_ if not k.startswith("received_date")) == \
        _MAIN_AUDIT_KEYS


async def test_a_registration_without_a_receipt_date_is_what_it_was(rolled_back_db, monkeypatch):
    db = rolled_back_db
    out = await _register_with_receipt(db, monkeypatch, _receipt_bytes("none"), None)
    job = await db.get(RceDeliveryJob, uuid.UUID(out["job"]["job_id"]))
    await db.refresh(job)
    assert job.received_date is None and job.stage_detail == {}
    assert out["job"]["received_on"] is None
    (audit,) = await _receipt_audit_rows(db, job.id)
    assert sorted(audit.metadata_) == _MAIN_AUDIT_KEYS


async def test_the_same_instant_written_three_ways_is_one_job(rolled_back_db, monkeypatch):
    from app.tefca_registry.rce import receipt_time as rt

    db = rolled_back_db
    raw = _receipt_bytes("one instant")
    forms = ["2026-12-03T23:30:00-05:00", "2026-12-04T04:30:00+00:00", "2026-12-04T04:30:00Z"]
    job_ids = [(await _register_with_receipt(db, monkeypatch, raw, f))["job"]["job_id"]
               for f in forms]
    assert len(set(job_ids)) == 1
    job = await db.get(RceDeliveryJob, uuid.UUID(job_ids[0]))
    await db.refresh(job)
    assert job.received_date == datetime(2026, 12, 4, 4, 30)
    # the job keeps the FIRST registration's evidence; each request's own string is in its audit row
    assert job.stage_detail[rt.STAGE_DETAIL_KEY]["received_date_submitted"] == forms[0]
    audits = await _receipt_audit_rows(db, job.id)
    assert sorted(a.metadata_["received_date_submitted"] for a in audits) == sorted(forms)
    assert all(a.metadata_["received_date_stored"] == "2026-12-04T04:30:00" for a in audits)
    assert not any("received_date_differs_from_job" in a.metadata_ for a in audits)


async def test_a_request_handed_an_existing_job_audits_what_the_job_holds(
        rolled_back_db, monkeypatch):
    """Identity is by date: another time of day on the same UTC day is the same job. The
    second request's audit row must not say its own value was stored."""
    db = rolled_back_db
    raw = _receipt_bytes("same day")
    first = await _register_with_receipt(db, monkeypatch, raw, "2026-12-03T23:30:00-05:00")
    second = await _register_with_receipt(db, monkeypatch, raw, "2026-12-04T09:00:00+00:00")
    assert second["job"]["job_id"] == first["job"]["job_id"]
    job = await db.get(RceDeliveryJob, uuid.UUID(first["job"]["job_id"]))
    await db.refresh(job)
    assert job.received_date == datetime(2026, 12, 4, 4, 30)          # unchanged by the second
    audits = {a.metadata_["received_date_submitted"]: a.metadata_
              for a in await _receipt_audit_rows(db, job.id)}
    later = audits["2026-12-04T09:00:00+00:00"]
    assert later["received_date_stored"] == "2026-12-04T04:30:00"
    assert later["received_date_differs_from_job"] is True
    assert later["received_date_this_request_normalised"] == "2026-12-04T09:00:00"
    assert "received_date_utc" not in later
    assert "received_date_differs_from_job" not in audits["2026-12-03T23:30:00-05:00"]


@_pytest.mark.parametrize("submitted", [
    "yesterday", "2026-13-01", " 2026-09-01", "2026-12-03T23:30:00+15:00",
    "2026-12-03T23:30:00+05:30:15", "0001-01-01T00:00:00+14:00",
])
async def test_a_refused_receipt_timestamp_leaves_no_file_no_job_and_no_audit_row(
        rolled_back_db, monkeypatch, submitted):
    import hashlib

    from fastapi import HTTPException

    from app.tefca_registry import models as reg

    db = rolled_back_db
    raw = _receipt_bytes("refused")
    sha = hashlib.sha256(raw).hexdigest()
    preserved = []
    with _pytest.raises(HTTPException) as refused:
        await _register_with_receipt(db, monkeypatch, raw, submitted, preserved=preserved)
    assert refused.value.status_code == 422
    assert preserved == []                                    # nothing written to storage
    assert (await db.execute(select(RceDeliveryJob)
                             .where(RceDeliveryJob.sha256 == sha))).scalars().all() == []
    rows = (await db.execute(
        select(reg.TefcaRegAuditLog)
        .where(reg.TefcaRegAuditLog.action == "rce_official_delivery_registered"))).scalars().all()
    assert [r for r in rows if (r.metadata_ or {}).get("sha256") == sha] == []


async def test_the_worker_copies_the_utc_value_to_the_intake_and_the_evidence_survives(
        rolled_back_db, monkeypatch, tmp_path):
    """Registration with an offset, then the real worker stages: the intake's `received_at`
    is the same UTC value, and the evidence is still on the job after every heartbeat and
    the terminal write merged into `stage_detail`."""
    from app.tefca_registry.rce import intake as intake_module
    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce import receipt_time as rt
    from app.tefca_registry.rce.field_map import RCE_FIELDS

    db = rolled_back_db
    rows = make_rows(3, arc="9.99.777.91")
    raw = ("\r\n".join(["|".join(RCE_FIELDS)]
                       + ["|".join(r[f] for f in RCE_FIELDS) for r in rows])
           + "\r\n").encode("utf-8")
    path = tmp_path / "preserved.csv"
    path.write_bytes(raw)
    out = await _register_with_receipt(db, monkeypatch, raw, "2026-12-03T23:30:00-05:00",
                                       label=f"{SYN}-RECEIPT-WORKER")
    monkeypatch.setattr(intake_module, "preserve_original",
                        lambda raw_bytes, sha256, filename: str(path))
    job = await db.get(RceDeliveryJob, uuid.UUID(out["job"]["job_id"]))
    job.storage_path, job.state, job.attempt_count = str(path), RceDeliveryJob.STATE_RUNNING, 1
    await db.commit()
    evidence = dict(job.stage_detail[rt.STAGE_DETAIL_KEY])

    state = await delivery_runner._run_stages(db, job, {})
    assert state == RceDeliveryJob.STATE_SUCCEEDED

    await db.refresh(job)
    intake = await db.get(m.RceSourceIntake, job.source_intake_id)
    assert intake.received_at == job.received_date == datetime(2026, 12, 4, 4, 30)
    assert job.stage_detail[rt.STAGE_DETAIL_KEY] == evidence
    assert job.stage_detail["RECONCILIATION"]["passed"] is True       # merged alongside it
    assert job.to_dict()["stage_detail"][rt.STAGE_DETAIL_KEY] == evidence

    # ... and after a terminal failure write as well.
    await jobs.finish_failed(db, job.id, "synthetic", detail={"PARSING": {"note": "x"}})
    await db.refresh(job)
    assert job.stage_detail[rt.STAGE_DETAIL_KEY] == evidence


# ── the deprecated synchronous route, same rules (2026-12-06) ────────────────
# `POST /deliveries` has no job row; what was submitted is kept on the intake's
# own row. The route body is called with a rolled-back session; the upload scan
# and the file write are replaced, `ingest_delivery` and its INSERT are real.

async def _sync_upload_with_receipt(db, monkeypatch, raw, received_date, *, preserved=None,
                                    delimiter="pipe"):
    from types import SimpleNamespace

    from app.tefca_registry.rce import intake as intake_module
    from app.tefca_registry.rce import routes as sync_routes

    async def no_scan(*args, **kwargs):
        return None

    def no_write(raw_bytes, sha256, filename):
        if preserved is not None:
            preserved.append(sha256)
        return "(synthetic)"

    monkeypatch.setattr(intake_module, "preserve_original", no_write)
    request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
    user = SimpleNamespace(id=None, email="pm@test.local", role="program_manager")
    return await sync_routes._upload_delivery_body(
        request, _ReceiptUpload(raw), f"{SYN}-SYNC-RECEIPT", delimiter, received_date, db, user,
        no_scan, intake_module.IntakeError, intake_module.ingest_delivery)


async def _intakes_for_bytes(db, raw):
    import hashlib

    from app.tefca_registry.rce import models as m
    return (await db.execute(select(m.RceSourceIntake).where(
        m.RceSourceIntake.sha256 == hashlib.sha256(raw).hexdigest()))).scalars().all()


@_pytest.mark.parametrize("submitted,stored", [
    ("2026-12-03T23:30:00-05:00", datetime(2026, 12, 4, 4, 30)),     # west, next UTC day
    ("2026-12-04T02:00:00+05:30", datetime(2026, 12, 3, 20, 30)),    # east, previous UTC day
    ("2026-12-04T04:30:00Z", datetime(2026, 12, 4, 4, 30)),
])
async def test_sync_upload_stores_an_offset_receipt_timestamp_as_utc(
        rolled_back_db, monkeypatch, submitted, stored):
    db = rolled_back_db
    raw = _receipt_bytes(f"sync {submitted}")
    out = await _sync_upload_with_receipt(db, monkeypatch, raw, submitted)
    (intake,) = await _intakes_for_bytes(db, raw)
    await db.refresh(intake)
    assert str(intake.id) == str(out["intake_id"])
    assert intake.received_at == stored
    assert intake.source_metadata["ip"] == "127.0.0.1"
    assert intake.source_metadata["receipt_timestamp"] == {
        "received_date_submitted": submitted,
        "received_date_normalised": stored.isoformat(),
        "received_date_had_offset": True,
        "received_date_normalisation": "converted_to_utc",
        "received_date_utc": stored.isoformat() + "+00:00",
    }


@_pytest.mark.parametrize("submitted", ["2026-08-21", "2026-08-21T10:15:00"])
async def test_sync_upload_stores_a_receipt_timestamp_without_an_offset_as_written(
        rolled_back_db, monkeypatch, submitted):
    db = rolled_back_db
    raw = _receipt_bytes(f"sync {submitted}")
    await _sync_upload_with_receipt(db, monkeypatch, raw, submitted)
    (intake,) = await _intakes_for_bytes(db, raw)
    await db.refresh(intake)
    assert intake.received_at == datetime.fromisoformat(submitted)      # what main stored
    assert intake.source_metadata["ip"] == "127.0.0.1"
    assert intake.source_metadata["receipt_timestamp"] == {
        "received_date_submitted": submitted,
        "received_date_normalised": datetime.fromisoformat(submitted).isoformat(),
        "received_date_had_offset": False,
        "received_date_normalisation": "none_no_offset_submitted",
    }


async def test_sync_upload_without_a_receipt_date_is_what_it_was(rolled_back_db, monkeypatch):
    db = rolled_back_db
    raw = _receipt_bytes("sync none")
    before = datetime.utcnow()
    await _sync_upload_with_receipt(db, monkeypatch, raw, None)
    (intake,) = await _intakes_for_bytes(db, raw)
    await db.refresh(intake)
    assert intake.source_metadata["ip"] == "127.0.0.1"
    assert "receipt_timestamp" not in intake.source_metadata      # nothing added
    assert intake.received_at >= before.replace(microsecond=0)          # the upload time


@_pytest.mark.parametrize("submitted", [
    "yesterday", "2026-13-01", " 2026-08-21", "2026-12-03T23:30:00+15:00",
    "2026-12-03T23:30:00+05:30:15", "0001-01-01T00:00:00+14:00",
])
async def test_sync_upload_refuses_a_bad_receipt_timestamp_and_stores_nothing(
        rolled_back_db, monkeypatch, submitted):
    from fastapi import HTTPException

    db = rolled_back_db
    raw = _receipt_bytes("sync refused")
    preserved = []
    with _pytest.raises(HTTPException) as refused:
        await _sync_upload_with_receipt(db, monkeypatch, raw, submitted, preserved=preserved)
    assert refused.value.status_code == 422
    assert refused.value.detail.startswith("received_date ")
    assert preserved == [] and await _intakes_for_bytes(db, raw) == []


async def test_sync_upload_evidence_makes_no_false_claim_on_a_failed_intake(
        rolled_back_db, monkeypatch):
    """When the structure cannot be established, `ingest_delivery` records a FAILED intake
    with the caller's metadata but WITHOUT the stated receipt date (existing behaviour, not
    changed here: `received_at` is then the ingest time). The evidence therefore says what
    the request's value normalises to, never that it was stored."""
    from fastapi import HTTPException

    db = rolled_back_db
    raw = _receipt_bytes("sync failed intake")
    with _pytest.raises(HTTPException) as refused:
        await _sync_upload_with_receipt(db, monkeypatch, raw, "2026-12-03T23:30:00-05:00",
                                        delimiter="semicolon")
    assert refused.value.status_code == 422
    (intake,) = await _intakes_for_bytes(db, raw)
    await db.refresh(intake)
    assert intake.status == "FAILED"
    evidence = intake.source_metadata["receipt_timestamp"]
    assert evidence["received_date_normalised"] == "2026-12-04T04:30:00"
    assert "received_date_stored" not in evidence
    assert intake.received_at != datetime(2026, 12, 4, 4, 30)           # the existing drop


async def test_reaper_recovers_a_job_whose_worker_died_after_reconciliation_passed(
        rolled_back_db):
    """Reproduces DEV job bb116cd7-d579-4cd4-9f97-bf7e9d31ef4a (2026-09-17).

    The delivery reconciled 7/7 and persisted a passing snapshot; the worker
    then went silent (its heartbeat never advanced again) before it could
    write SUCCEEDED onto the job row or close the RECONCILIATION stage event.
    The reaper found it 30+ minutes later and, under the old logic, declared
    it FAILED ("worker_stopped_without_reporting") - discarding real, evidenced
    work and leaving the RECONCILIATION stage event stuck at STARTED forever.

    A snapshot already existing is exactly the signal the reaper can use to
    tell "died before finishing" apart from "died after finishing, before
    saying so". It must finalize the second case as SUCCEEDED, the same way
    the runner itself would have, and close out the dangling stage event.
    """
    db = rolled_back_db
    rows = make_rows(3, arc="9.99.777.66")
    intake_id, job = await seed_intake(db, rows)

    # Run the real pipeline to a genuine, passing completion first.
    state, _ = await _run_recoverable(db, job, intake_id, 3)
    assert state == RceDeliveryJob.STATE_SUCCEEDED
    await db.refresh(job)
    assert job.state == RceDeliveryJob.STATE_SUCCEEDED
    assert job.stage == RceDeliveryJob.STAGE_READY

    # Now simulate exactly what the incident showed: the worker died between
    # persisting the snapshot and writing that outcome back onto the job -
    # the job reverts to RUNNING/RECONCILIATION with a stale heartbeat, and
    # its RECONCILIATION stage event reverts to STARTED/open.
    from datetime import timedelta
    recon_event = (await db.execute(
        select(tm.RceDeliveryStageEvent).where(
            tm.RceDeliveryStageEvent.job_id == job.id,
            tm.RceDeliveryStageEvent.stage == "RECONCILIATION"))).scalar_one()
    recon_event.status = "STARTED"
    recon_event.completed_at = None
    job.state = RceDeliveryJob.STATE_RUNNING
    job.stage = RceDeliveryJob.STAGE_RECONCILIATION
    job.completed_at = None
    job.reconciliation_passed = None
    job.active_marker = True
    job.heartbeat_at = datetime.utcnow() - timedelta(seconds=jobs.STALE_HEARTBEAT_SECONDS + 1)
    await db.commit()

    reaped = await jobs.reap_stale_jobs(db)
    assert len(reaped) == 1 and reaped[0]["job_id"] == str(job.id)
    assert reaped[0]["outcome"] == "recovered_succeeded"

    await db.refresh(job)
    assert job.state == RceDeliveryJob.STATE_SUCCEEDED
    assert job.stage == RceDeliveryJob.STAGE_READY
    assert job.completed_at is not None
    assert job.reconciliation_passed is True
    assert job.active_marker is None
    assert job.error_reason is None

    events = {e["stage"]: e for e in await stage_events.timeline(db, job.id)}
    assert events["RECONCILIATION"]["status"] == "COMPLETED"


async def test_reaper_still_fails_a_job_that_never_reached_reconciliation(
        rolled_back_db):
    """A worker that dies before any snapshot exists must still be FAILED.

    The recovery path in reap_stale_jobs is keyed on a snapshot existing for
    the job; without one, a stale job is exactly what it always was - dead
    with nothing to show for it - and must not be silently upgraded.
    """
    db = rolled_back_db
    from datetime import timedelta
    job = RceDeliveryJob(
        id=uuid.uuid4(), identity=uuid.uuid4().hex, delivery_label=f"{SYN}-STUCK",
        original_filename="stuck.csv", storage_path="(synthetic)", sha256="1" * 64,
        file_size_bytes=1, state=RceDeliveryJob.STATE_RUNNING,
        stage=RceDeliveryJob.STAGE_CURATION, active_marker=True, registered_by=SYN,
        created_at=datetime.utcnow(), started_at=datetime.utcnow(),
        heartbeat_at=datetime.utcnow() - timedelta(seconds=jobs.STALE_HEARTBEAT_SECONDS + 1),
        attempt_count=1, stage_detail={})
    db.add(job)
    await db.commit()

    reaped = await jobs.reap_stale_jobs(db)
    assert len(reaped) == 1
    assert reaped[0]["outcome"] == "failed"

    await db.refresh(job)
    assert job.state == RceDeliveryJob.STATE_FAILED
    assert job.error_reason == jobs.REAPED_REASON
    assert job.active_marker is None


async def test_migration_revision_probe_failure_does_not_hang_the_job(
        rolled_back_db, monkeypatch):
    """Reproduces DEV job fb32f946 (2026-09-17, third occurrence of the same
    seven-record mixed-NPI delivery).

    Live container logs proved the exact trigger: `migration_revision()`,
    called from inside `persist_snapshot()` as a constructor keyword
    argument on the pipeline's own long-lived session, hit
    `InsufficientPrivilegeError: permission denied for table
    alembic_version` (DEV's `docuaction_app` role carries no grant on that
    table at all - confirmed read-only, not something this fix changes).
    The exception was individually caught and rolled back inside
    `migration_revision` itself, but that left the pipeline's session
    unable to complete the reconciliation stage's later work: no exception
    ever reached the job's own error handling, the RECONCILIATION stage
    event never closed, and the job sat at RUNNING forever. A
    MissingGreenlet-class error surfaced moments later in an unrelated
    scheduler poll tick on a different session - a session/connection
    stayed unusable, not merely a caught-and-handled failure.

    `migration_revision()` now runs on its own throwaway session
    (`_migration_revision_isolated`), so a failure there can never touch
    the caller's session. This test forces that exact failure and asserts
    the job still finalizes normally, with "unknown" recorded as the
    revision - the same honest fallback the function already promised.
    """
    db = rolled_back_db
    rows = make_rows(3, arc="9.99.777.67")
    intake_id, job = await seed_intake(db, rows)

    async def boom(db_):
        raise RuntimeError(
            "synthetic: permission denied for table alembic_version")

    monkeypatch.setattr(reconciliation, "migration_revision", boom)

    state, detail = await _run_recoverable(db, job, intake_id, 3)
    assert state == RceDeliveryJob.STATE_SUCCEEDED
    await db.refresh(job)
    assert job.state == RceDeliveryJob.STATE_SUCCEEDED
    assert job.completed_at is not None
    assert job.reconciliation_passed is True
    assert job.stage == RceDeliveryJob.STAGE_READY

    snapshot = await reconciliation.latest_snapshot(db, job.id)
    assert snapshot is not None and snapshot.passed is True
    assert snapshot.migration_revision == "unknown"

    events = {e["stage"]: e for e in await stage_events.timeline(db, job.id)}
    assert events["RECONCILIATION"]["status"] == "COMPLETED"
    assert "READY_FOR_REVIEW" in events


async def test_duplicate_source_id_reaches_a_terminal_state_promptly(rolled_back_db):
    """DIAGNOSTIC REPRODUCTION (2026-09-23): the fx1/fx3/fx1-retry incidents
    (2026-09-21) all stalled near PROMOTION with the generic
    `worker_stopped_without_reporting`, reaped only after the ~1800s
    stale-heartbeat threshold, on fixtures with a deliberate duplicate
    source `id`. `assert_ids_unique` correctly raises `SnapshotRefused`
    inside `apply_snapshot_effects`; `_snapshot_effects()` in
    delivery_runner.py catches it and returns `{"completed": False, ...}`
    without raising. This test proves, on a REAL Postgres connection (not a
    mock), whether the job then reaches a terminal state within a bounded
    window or hangs — and if it hangs, WHERE, by bounding the whole run in
    `asyncio.wait_for` so a stall fails this test loudly in seconds rather
    than the suite silently for 1800s+.
    """
    import asyncio

    from app.tefca_registry.rce import snapshot_effects

    rows = make_rows(3, arc="9.99.777.7X")
    rows[1]["id"] = rows[0]["id"]  # duplicate source id -> not 1:1 on the intake
    db = rolled_back_db
    intake_id, job = await seed_intake(db, rows)

    try:
        state, detail = await asyncio.wait_for(
            _run_recoverable(db, job, intake_id, 3), timeout=30)
    except asyncio.TimeoutError:
        raise AssertionError(
            "REPRODUCED: run_delivery_job did not reach a terminal state "
            "within 30s of the duplicate-source-id SnapshotRefused failure "
            "at the snapshot-effects step. This is the worker_stopped_"
            "without_reporting stall (APP-DEFECT-001), not a database lock "
            "wait proven elsewhere in this run."
        )

    # Whatever the terminal state, it must actually BE terminal -- not left
    # RUNNING for the reaper to guess about later.
    await db.refresh(job)
    assert job.state in (RceDeliveryJob.STATE_SUCCEEDED, RceDeliveryJob.STATE_FAILED), (
        f"job left in non-terminal state {job.state!r} after the run returned "
        f"{state!r} -- this is the false-terminal-state failure mode"
    )
    assert job.state == state

    events = {e["stage"]: e for e in await stage_events.timeline(db, job.id)}
    assert "MATCHING" in events, "MATCHING event was never written -- the " \
        "follow-on work after PROMOTION did not run to completion"
    matching_detail = events["MATCHING"]["detail"] or {}
    snap_summary = matching_detail.get("snapshot")
    assert snap_summary is not None and snap_summary.get("completed") is False
    assert snap_summary.get("error") and "not 1:1" in snap_summary["error"], (
        f"the true SnapshotRefused reason was not preserved on MATCHING: "
        f"{snap_summary!r}"
    )

    # A FAILED source_snapshot row must exist so the delivery cannot be
    # approved or become current -- the fail-closed guarantee the effects
    # guard exists to provide.
    tip = await snapshot_effects.snapshot_tip(db, intake_id)
    assert tip is not None and tip.status == "FAILED", (
        f"expected a FAILED source_snapshot tip, got {tip!r}"
    )

    # No review-readiness event may be emitted for a delivery whose snapshot
    # effects never completed.
    assert "READY_FOR_REVIEW" not in events or job.state != RceDeliveryJob.STATE_SUCCEEDED \
        or events["READY_FOR_REVIEW"]["detail"].get("snapshot_id") != str(tip.id), (
        "READY_FOR_REVIEW must never point at a FAILED snapshot"
    )


async def test_close_stage_survives_an_event_expired_by_intervening_commits(
        rolled_back_db):
    """Direct unit-level pin on the exact APP-DEFECT-001 mechanism, without
    depending on the duplicate-source-id/SnapshotRefused path at all: any
    number of commits or rollbacks on the SAME session between `open_stage`
    and `close_stage`, on ANY OTHER row, must not make `close_stage` raise
    `MissingGreenlet`/`PendingRollbackError`. Forces the exact expiry this
    incident depended on directly, rather than relying on the delivery
    pipeline to reproduce the right number of intervening commits.
    """
    db = rolled_back_db
    rows = make_rows(1, arc="9.99.777.90")
    intake_id, job = await seed_intake(db, rows)
    job_id = job.id
    ev = await stage_events.open_stage(db, job_id, "QUALITY")

    # Simulate the PROMOTION follow-on work's commits/rollbacks on a
    # completely unrelated row -- this is what expires `ev`'s attributes.
    other = tm.RceDeliveryStageEvent(
        job_id=job_id, stage="MATCHING", status="COMPLETED",
        started_at=datetime.utcnow(), completed_at=datetime.utcnow(),
        correlation_id=str(job_id))
    db.add(other)
    await db.commit()
    await db.rollback()  # exactly what `_settle()` does on a caught failure
    db.add(tm.RceDeliveryStageEvent(
        job_id=job_id, stage="RELATIONSHIPS", status="COMPLETED",
        started_at=datetime.utcnow(), completed_at=datetime.utcnow(),
        correlation_id=str(job_id)))
    await db.commit()

    # `ev` is now expired by three intervening commits/rollbacks it had no
    # part in. Before the fix, this raised MissingGreenlet here.
    closed = await stage_events.close_stage(db, ev, "COMPLETED", output_count=3)
    assert closed.status == "COMPLETED"
    assert closed.started_at is not None
    assert closed.completed_at is not None
    assert closed.completed_at >= closed.started_at

    # And the session must still be usable afterward -- not left in
    # PendingRollbackError for the next statement, the way the real
    # incident poisoned everything downstream of the failed close.
    again = await db.execute(select(tm.RceDeliveryStageEvent)
                             .where(tm.RceDeliveryStageEvent.id == ev.id))
    assert again.scalar_one().status == "COMPLETED"


# ── snapshot date given at registration (2026-12-06) ─────────────────────────
# Database-backed half of tests/test_registration_snapshot_date_2026_12_06.py.

_BASIS = "synthetic transmittal naming the extract date"


def _registration_carrier(snapshot):
    from app.tefca_registry.rce import snapshot_date as sd
    return sd.registration_carrier(snapshot_date=snapshot, basis=_BASIS,
                                   recorded_by="pm@test.local", actor_role="program_manager")


async def _snapshot_audit_rows(db, intake_id):
    from app.tefca_registry import models as reg
    rows = (await db.execute(
        select(reg.TefcaRegAuditLog)
        .where(reg.TefcaRegAuditLog.action == "source_snapshot_date_recorded"))).scalars().all()
    return [r for r in rows if (r.metadata_ or {}).get("source_intake_id") == str(intake_id)]


async def test_a_snapshot_date_given_at_registration_is_on_the_intake_for_the_first_quality_run(
        rolled_back_db, monkeypatch):
    from datetime import timedelta

    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce import quality_rules as qr
    from app.tefca_registry.rce import run_selection
    from app.tefca_registry.rce import snapshot_date as sd

    db = rolled_back_db
    today = datetime.utcnow().date()
    intake_id, job = await seed_intake(db, make_rows(3, arc="9.99.777.71"))
    carrier = _registration_carrier(today)
    job.stage_detail = {sd.REGISTRATION_KEY: carrier}     # as request_job writes it
    await db.commit()

    applied = await delivery_runner._apply_registration_snapshot(
        db, carrier, job=job, job_id=job.id, intake_id=intake_id, actor=SYN)
    assert applied == {"applied": True, "snapshot_date": today.isoformat()}

    intake = await db.get(m.RceSourceIntake, intake_id)
    await db.refresh(intake)
    meta = intake.source_metadata
    assert meta["snapshot_date"] == today.isoformat() and meta["snapshot_date_basis"] == _BASIS
    assert meta["snapshot_date_recorded_by"] == "pm@test.local"
    assert meta["snapshot_date_recorded_via"] == "registration"
    assert meta["origin"] == "synthetic test fixture"          # nothing else replaced
    (audit,) = await _snapshot_audit_rows(db, intake_id)
    assert audit.actor_email == "pm@test.local"
    assert audit.metadata_["job_id"] == str(job.id)
    assert audit.metadata_["executor"] == "delivery_worker"
    assert audit.metadata_["recorded_via"] == "registration"
    assert audit.metadata_["previous_snapshot_date"] is None

    # The FIRST quality run of this delivery (effective date set only here).
    monkeypatch.setattr(qr, "FMT_003_V1_1_EFFECTIVE", today - timedelta(days=1))
    state, _ = await _run_recoverable(db, job, intake_id, 3)
    assert state == RceDeliveryJob.STATE_SUCCEEDED
    runs = await run_selection.run_history(db, intake_id)
    assert len(runs) == 1
    run = await run_selection.current_run(db, intake_id)
    block = run.assessment_metadata["fmt_003"]
    assert (block["version"], block["snapshot_date"]) == ("1.1.0", today.isoformat())

    # The carrier survives every stage report merged into stage_detail.
    await db.refresh(job)
    assert job.stage_detail[sd.REGISTRATION_KEY] == carrier
    assert job.stage_detail["RECONCILIATION"]["passed"] is True


async def test_a_delivery_registered_without_a_date_is_processed_as_before(
        rolled_back_db, monkeypatch):
    from datetime import timedelta

    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce import quality_rules as qr
    from app.tefca_registry.rce import run_selection

    db = rolled_back_db
    intake_id, job = await seed_intake(db, make_rows(3, arc="9.99.777.72"))
    monkeypatch.setattr(qr, "FMT_003_V1_1_EFFECTIVE",
                        datetime.utcnow().date() - timedelta(days=1))
    state, _ = await _run_recoverable(db, job, intake_id, 3)
    assert state == RceDeliveryJob.STATE_SUCCEEDED
    intake = await db.get(m.RceSourceIntake, intake_id)
    assert "snapshot_date" not in (intake.source_metadata or {})
    assert await _snapshot_audit_rows(db, intake_id) == []
    run = await run_selection.current_run(db, intake_id)
    assert (run.assessment_metadata["fmt_003"]["version"],
            run.assessment_metadata["fmt_003"]["reason"]) == ("1.0.0", "snapshot_date_absent")


async def test_a_date_refused_at_ingest_does_not_stop_the_delivery(rolled_back_db):
    from datetime import timedelta

    from app.tefca_registry.rce import models as m

    db = rolled_back_db
    intake_id, job = await seed_intake(db, make_rows(2, arc="9.99.777.73"))
    after_receipt = _registration_carrier(datetime.utcnow().date() + timedelta(days=2))
    applied = await delivery_runner._apply_registration_snapshot(
        db, after_receipt, job=job, job_id=job.id, intake_id=intake_id, actor=SYN)
    assert applied["applied"] is False and applied["reason"] == "refused"
    # The rollback expired the job; the runner reloaded it, so the stages that
    # follow can read it (they failed with MissingGreenlet before that reload).
    intake = await db.get(m.RceSourceIntake, intake_id)
    assert "snapshot_date" not in (intake.source_metadata or {})
    assert await _snapshot_audit_rows(db, intake_id) == []
    state, _ = await _run_recoverable(db, job, intake_id, 2)
    assert state == RceDeliveryJob.STATE_SUCCEEDED


class _Upload:
    def __init__(self, raw, filename="synthetic-registration.csv"):
        self._raw, self.filename = raw, filename

    async def read(self):
        return self._raw


async def _register(db, monkeypatch, raw, *, snapshot_date=None, basis=None, preserved=None):
    """Call the registration route's function with a rolled-back session. The
    upload scan and the file write are replaced; everything else is real."""
    from types import SimpleNamespace

    from fastapi import Response

    import app.api.routes as api_routes
    from app.tefca_registry.rce import delivery_routes, intake

    async def no_scan(*args, **kwargs):
        return None

    def no_write(raw_bytes, sha256, filename):
        if preserved is not None:
            preserved.append(sha256)
        return "(synthetic)"

    monkeypatch.setattr(api_routes, "_scan_upload_or_reject", no_scan)
    monkeypatch.setattr(intake, "preserve_original", no_write)
    request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
    user = SimpleNamespace(id=None, email="pm@test.local", role="program_manager")
    return await delivery_routes.register_official_delivery(
        request=request, response=Response(), file=_Upload(raw),
        delivery_period=f"{SYN}-REG", source="ONC/RCE", received_date=None,
        government_reference=None, notes=None, delimiter="pipe",
        snapshot_date=snapshot_date, snapshot_date_basis=basis, db=db, user=user)


async def _registered_audit_rows(db, job_id):
    from app.tefca_registry import models as reg
    rows = (await db.execute(
        select(reg.TefcaRegAuditLog)
        .where(reg.TefcaRegAuditLog.action == "rce_official_delivery_registered"))).scalars().all()
    return [r for r in rows if (r.metadata_ or {}).get("job_id") == str(job_id)]


async def test_registration_carries_the_snapshot_date_in_the_job_s_own_insert(
        rolled_back_db, monkeypatch):
    import pytest
    from fastapi import HTTPException

    from app.tefca_registry.rce import snapshot_date as sd

    db = rolled_back_db
    today = datetime.utcnow().date().isoformat()
    raw = f"id|name\r\n{uuid.uuid4()}|{SYN} registration with date\r\n".encode()

    first = await _register(db, monkeypatch, raw, snapshot_date=today, basis=_BASIS)
    job = await db.get(RceDeliveryJob, uuid.UUID(first["job"]["job_id"]))
    carrier = job.stage_detail[sd.REGISTRATION_KEY]
    assert (carrier["snapshot_date"], carrier["basis"]) == (today, _BASIS)
    assert carrier["recorded_by"] == "pm@test.local"
    assert first["job"]["stage_detail"][sd.REGISTRATION_KEY]["basis"] == _BASIS
    (audit,) = await _registered_audit_rows(db, job.id)
    assert audit.metadata_["snapshot_date"] == today
    assert audit.metadata_["snapshot_date_basis"] == _BASIS

    # A second click with the same values is the same registration.
    again = await _register(db, monkeypatch, raw, snapshot_date=today, basis=_BASIS)
    assert again["job"]["job_id"] == first["job"]["job_id"]

    # A different date, a different basis, or none: refused, nothing written.
    audits_before = len(await _registered_audit_rows(db, job.id))
    for kwargs in ({"snapshot_date": "2026-01-05", "basis": _BASIS},
                   {"snapshot_date": today, "basis": _BASIS + " (revised)"},
                   {}):
        with pytest.raises(HTTPException) as refused:
            await _register(db, monkeypatch, raw, **kwargs)
        assert refused.value.status_code == 409
        assert str(job.id) in refused.value.detail
    assert len(await _registered_audit_rows(db, job.id)) == audits_before
    await db.refresh(job)
    assert job.stage_detail[sd.REGISTRATION_KEY] == carrier


async def test_registration_without_a_date_is_what_it_was_and_a_later_date_is_refused(
        rolled_back_db, monkeypatch):
    import pytest
    from fastapi import HTTPException

    db = rolled_back_db
    raw = f"id|name\r\n{uuid.uuid4()}|{SYN} registration without date\r\n".encode()
    first = await _register(db, monkeypatch, raw)
    job = await db.get(RceDeliveryJob, uuid.UUID(first["job"]["job_id"]))
    assert job.stage_detail == {}
    (audit,) = await _registered_audit_rows(db, job.id)
    assert "snapshot_date" not in audit.metadata_ and "snapshot_date_basis" not in audit.metadata_
    assert sorted(audit.metadata_) == ["correlation_id", "delivery_period", "file_size_bytes",
                                       "government_reference", "job_id", "original_filename",
                                       "sha256", "source"]
    with pytest.raises(HTTPException) as refused:
        await _register(db, monkeypatch, raw,
                        snapshot_date=datetime.utcnow().date().isoformat(), basis=_BASIS)
    assert refused.value.status_code == 409


async def test_a_refused_snapshot_date_leaves_no_trace(rolled_back_db, monkeypatch):
    from datetime import timedelta

    import pytest
    from fastapi import HTTPException

    db = rolled_back_db
    raw = f"id|name\r\n{uuid.uuid4()}|{SYN} refused registration\r\n".encode()
    sha = __import__("hashlib").sha256(raw).hexdigest()
    preserved = []
    future = (datetime.utcnow().date() + timedelta(days=2)).isoformat()
    for kwargs in ({"snapshot_date": future, "basis": _BASIS},
                   {"snapshot_date": "2026-12-02", "basis": "short"},
                   {"snapshot_date": None, "basis": _BASIS},
                   {"snapshot_date": "2026-12-02T00:00:00", "basis": _BASIS}):
        with pytest.raises(HTTPException) as refused:
            await _register(db, monkeypatch, raw, preserved=preserved, **kwargs)
        assert refused.value.status_code == 422
    assert preserved == []
    jobs_for_file = (await db.execute(
        select(RceDeliveryJob).where(RceDeliveryJob.sha256 == sha))).scalars().all()
    assert jobs_for_file == []


# ── the worker splice itself: `_run_stages`, Area 1 included (2026-12-06) ────
# The tests above call `_apply_registration_snapshot` directly and skip Area 1.
# These run `_run_stages` on a QUEUED-style job whose bytes are on disk, so what
# they prove is the ORDER: the date reaches the intake after Area 1 created it
# and before the quality stage reads it. Moving the splice after the quality
# stage, or reading the carrier from another key, fails the first test
# (mutations run and recorded in the evidence folder, 2026-12-06).

async def _job_with_bytes_on_disk(db, tmp_path, monkeypatch, *, arc, stage_detail):
    import hashlib

    from app.tefca_registry.rce import intake as intake_module
    from app.tefca_registry.rce.field_map import RCE_FIELDS

    rows = make_rows(3, arc=arc)
    raw = ("\r\n".join(["|".join(RCE_FIELDS)]
                       + ["|".join(r[f] for f in RCE_FIELDS) for r in rows])
           + "\r\n").encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    path = tmp_path / f"{sha}.csv"
    path.write_bytes(raw)
    # Area 1 preserves again by content hash; keep that write inside tmp_path.
    monkeypatch.setattr(intake_module, "preserve_original",
                        lambda raw_bytes, sha256, filename: str(path))
    job = RceDeliveryJob(
        id=uuid.uuid4(), identity=hashlib.sha256(f"{sha}|{SYN}|{arc}".encode()).hexdigest(),
        delivery_label=f"{SYN}-RUN-STAGES", original_filename="synthetic.csv",
        storage_path=str(path), sha256=sha, file_size_bytes=len(raw),
        declared_delimiter="|", state=RceDeliveryJob.STATE_RUNNING,
        stage=RceDeliveryJob.STAGE_ACCEPTED, active_marker=True, registered_by=SYN,
        created_at=datetime.utcnow(), started_at=datetime.utcnow(),
        heartbeat_at=datetime.utcnow(), attempt_count=1, stage_detail=dict(stage_detail))
    db.add(job)
    await db.commit()
    return job


async def _first_quality_run(db, job):
    from app.tefca_registry.rce import run_selection

    await db.refresh(job)
    intake_id = job.source_intake_id
    assert intake_id is not None
    runs = await run_selection.run_history(db, intake_id)
    assert len(runs) == 1                       # the FIRST and only quality run
    return intake_id, await run_selection.current_run(db, intake_id)


async def test_run_stages_records_the_registration_date_before_the_first_quality_run(
        rolled_back_db, monkeypatch, tmp_path):
    from datetime import timedelta

    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce import quality_rules as qr
    from app.tefca_registry.rce import snapshot_date as sd

    db = rolled_back_db
    today = datetime.utcnow().date()
    carrier = _registration_carrier(today)
    job = await _job_with_bytes_on_disk(db, tmp_path, monkeypatch, arc="9.99.777.81",
                                        stage_detail={sd.REGISTRATION_KEY: carrier})
    # Set only here, so the quality stage reports which period it saw.
    monkeypatch.setattr(qr, "FMT_003_V1_1_EFFECTIVE", today - timedelta(days=1))

    state = await delivery_runner._run_stages(db, job, {})
    assert state == RceDeliveryJob.STATE_SUCCEEDED

    intake_id, run = await _first_quality_run(db, job)
    # What the quality stage OBSERVED on its first run: the audited date.
    block = run.assessment_metadata["fmt_003"]
    assert (block["version"], block["reason"], block["snapshot_date"]) == (
        "1.1.0", "snapshot_and_assessment_on_or_after_effective_date", today.isoformat())

    intake = await db.get(m.RceSourceIntake, intake_id)
    await db.refresh(intake)
    assert intake.source_metadata["snapshot_date"] == today.isoformat()
    assert intake.source_metadata["snapshot_date_recorded_via"] == "registration"
    (audit,) = await _snapshot_audit_rows(db, intake_id)
    assert audit.metadata_["job_id"] == str(job.id)
    # The audit row was written before the quality run started.
    assert audit.created_at <= run.started_at
    assert job.stage_detail[sd.APPLIED_KEY] == {"applied": True,
                                                "snapshot_date": today.isoformat()}
    assert job.stage_detail[sd.REGISTRATION_KEY] == carrier


async def test_run_stages_without_a_registration_date_records_none(
        rolled_back_db, monkeypatch, tmp_path):
    from datetime import timedelta

    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce import quality_rules as qr
    from app.tefca_registry.rce import snapshot_date as sd

    db = rolled_back_db
    job = await _job_with_bytes_on_disk(db, tmp_path, monkeypatch, arc="9.99.777.82",
                                        stage_detail={})
    monkeypatch.setattr(qr, "FMT_003_V1_1_EFFECTIVE",
                        datetime.utcnow().date() - timedelta(days=1))

    state = await delivery_runner._run_stages(db, job, {})
    assert state == RceDeliveryJob.STATE_SUCCEEDED

    intake_id, run = await _first_quality_run(db, job)
    block = run.assessment_metadata["fmt_003"]
    assert (block["version"], block["reason"]) == ("1.0.0", "snapshot_date_absent")
    intake = await db.get(m.RceSourceIntake, intake_id)
    await db.refresh(intake)
    assert "snapshot_date" not in intake.source_metadata
    assert await _snapshot_audit_rows(db, intake_id) == []
    assert sd.APPLIED_KEY not in job.stage_detail
    assert sd.REGISTRATION_KEY not in job.stage_detail

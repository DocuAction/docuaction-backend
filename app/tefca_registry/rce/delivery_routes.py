"""Official ONC/RCE delivery registration — asynchronous — and the job-keyed
delivery detail API (remediation contract 2026-09-17, section 6).

WHY THIS IS A SEPARATE ROUTER FROM `rce/routes.py`
──────────────────────────────────────────────────
That module carries a load-bearing statement in its docstring: AREA 1 HAS NO
MUTATING ROUTE. Its immutability guarantee is enforced "by absence rather than
by a guard clause", and the value of that claim depends on the module staying
small enough to verify by reading it. Adding a registration flow, a job poller
surface and a dashboard to it would bury that.

So the pipeline routes stay where they are and this holds the operational
surface Data Operations uses. Neither module gains a route that mutates Area 1;
this one does not touch Area 1 at all, it registers work and reports on it.

WHY THE SYNCHRONOUS UPLOAD ROUTE IS NOT REMOVED
───────────────────────────────────────────────
`POST /api/tefca/rce/deliveries` still exists. It is what the existing tests
exercise and the path the delivered Government population was ingested
through. It is now DEPRECATED (program_manager floor, `Deprecation` /
`Sunset` headers, audited use) in favour of the official route here.

WHO MAY REGISTER A DELIVERY
───────────────────────────
`require_role("program_manager")`.

The first version set this to `manager` (level 3), reasoning from the
`analyst -> contributor` alias. Independent review found that the CONTRACT
Analyst is not that alias: `case_assignment.ROLE_ANALYST` is `reviewer`, level
4, "Task 3/4/5 front-line reviewers" — and 4 is above 3. A manager floor would
have let the actual analyst role establish what the official Government source
data IS, which collapses the separation this workflow is built on.

The hierarchy is linear, so the only floor that excludes reviewer (4),
senior_analyst (5) and qalead (6) — every review-side role — is
program_manager (7). §3 of the workflow names the page as for "authorized Data
Operations/Program personnel", so that floor is the stated intent, not an
over-restriction. If a dedicated Data Operations role is ever introduced it
belongs between 6 and 7 and this constant is the one place to change.

THE JOB-KEYED DETAIL API (2026-09-17)
─────────────────────────────────────
`GET /delivery-jobs/{id}/detail` answers "what happened to this delivery" in
one call, keyed by the JOB id the registration receipt returned. A caller who
only has an intake id is served too: the id is resolved job-id first, then
intake-id when exactly one job produced it (`resolved_from` says which), and
an intake with several jobs is a 409 naming the candidates rather than a guess.

FIELD-LEVEL AUTHORIZATION. The route floor is viewer, because status, counts,
timeline and build identity carry no Government data value. The blocks that DO
- records, exceptions, lineage, audit - are filled only for reviewer and above
(`security.role_at_least`); a viewer receives `null` for each and
`availability.<block> = "requires_role:reviewer"`. Nothing is masked or
partially rendered: a block is either the real thing or absent with a reason.

WHAT THIS MODULE IMPORTS FROM LANE P (and what it does when they are absent)
    delivery_jobs.status_for_job(db, job)      preferred status derivation;
                                               falls back to `_fallback_status`
                                               computed from the traceability
                                               tables with status_model
    curation.apply_disposition(...)            analyst disposition on an issue;
                                               falls back to transition_issue +
                                               recompute_hold_status (documented
                                               in the response as `fallback`)
    reconciliation.persist_snapshot(...)       re-snapshot after an identifier
                                               decision; skipped with a note
                                               when absent
Reads (latest snapshot, timeline, dispositions, identifier events) are done
here directly against the traceability tables and never depend on lane P.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from contextvars import ContextVar

from sqlalchemy.exc import IntegrityError

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import (APIRouter, Depends, File, Form, HTTPException, Query,
                     Request, Response, UploadFile)
from pydantic import BaseModel, Field
from sqlalchemy import Text, cast, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.core import request_context
from app.core.database import get_db
from app.reports.engine.csv_engine import neutralise_row
from app.core.error_handler import create_error_response
from app.core.security import require_role, role_at_least
from app.tefca_registry.rce import receipt_time
from app.tefca_registry.rce import snapshot_date as sd
from app.tefca_registry.rce import status_model
from app.tefca_registry.rce import traceability_models as tm

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tefca/rce", tags=["TEFCA RCE Deliveries"])

#: The role floor for establishing official Government source data. See the
#: module docstring — it must sit ABOVE every review-side role.
DATA_OPERATIONS_ROLE = "program_manager"

#: Floor for evidence that carries delivered values (contract section 6).
EVIDENCE_ROLE = "reviewer"

#: Detail blocks that are null for a viewer.
REVIEWER_BLOCKS = ("records", "exceptions", "lineage", "audit")
#: Every block `availability` speaks about.
ALL_BLOCKS = ("records", "exceptions", "lineage", "audit", "verification", "reports")

#: Bounds the detail endpoint's per-request fan-out sessions GLOBALLY, so a
#: handful of concurrent detail views cannot exhaust the engine pool
#: (pool_size=5, max_overflow=10): at most 8 fan-out connections in flight
#: across all requests, on top of the request sessions themselves.
_DETAIL_FANOUT = asyncio.Semaphore(8)

AVAILABLE = "available"
NOT_YET = "not_yet"
NEVER_RAN = "never_ran"
NOT_CONFIGURED = "not_configured"
PROCESSING = "processing"
RECONSTRUCTED = "reconstructed"
UNAVAILABLE = "unavailable"
REQUIRES_REVIEWER = f"requires_role:{EVIDENCE_ROLE}"

#: What a Data Operations user should do after a failure, keyed by the stage
#: that failed. The words are the product's, fixed by the contract.
GUIDANCE_AREA1 = ("The file could not be parsed; the original bytes are preserved. "
                  "Correct the delivery file and register it as a NEW delivery.")
GUIDANCE_AFTER_AREA1 = ("Processing stopped after Area 1 was preserved. Review the "
                        "error, resolve the condition, and re-register the same file "
                        "as a new delivery; the failed job remains as history.")
GUIDANCE_UNKNOWN = ("Processing stopped before completion. Review the error reason, "
                    "resolve the condition, and register the delivery again as a NEW "
                    "delivery; this failed job remains as history.")
REMEDIATION_GUIDANCE = {
    "REGISTERED": GUIDANCE_AREA1, "RECEIPT_PRESERVED": GUIDANCE_AREA1,
    "SHA256": GUIDANCE_AREA1, "SCHEMA_VALIDATION": GUIDANCE_AREA1,
    "PARSING": GUIDANCE_AREA1, "ACCEPTED": GUIDANCE_AREA1,
    "QUALITY": GUIDANCE_AFTER_AREA1, "CURATION": GUIDANCE_AFTER_AREA1,
    "MATCHING": GUIDANCE_AFTER_AREA1, "PROMOTION": GUIDANCE_AFTER_AREA1,
    "RELATIONSHIPS": GUIDANCE_AFTER_AREA1, "VERIFICATION": GUIDANCE_AFTER_AREA1,
    "VERIFICATION_READINESS": GUIDANCE_AFTER_AREA1,
    "RECONCILIATION": GUIDANCE_AFTER_AREA1, "READY_FOR_REVIEW": GUIDANCE_AFTER_AREA1,
    "REPORT_GENERATION": GUIDANCE_AFTER_AREA1,
}

#: Cap on the audit union so one delivery of 23K lines cannot return 23K
#: disposition events in one page.
AUDIT_SOURCE_CAP = 2000


def _client_ip(request: Request):
    from app.core.client_ip import get_client_ip
    return get_client_ip(request)


def _parse_received(received_date: Optional[str]):
    """Strict ISO parsing. A malformed date is refused, never defaulted to now.

    The same rule the synchronous route applies, for the same reason: silently
    recording today as the receipt date records a date that is simply wrong, and
    the receipt date is a fact about the Government's transmission.

    Returns `receipt_time.ReceivedDate` (or None): the value to STORE - a value
    submitted with an offset is converted to UTC, one without is unchanged - and
    the exact string submitted. Every refusal is a 422.
    """
    try:
        return receipt_time.normalise_received(received_date)
    except receipt_time.ReceivedDateRefused as exc:
        raise HTTPException(422, str(exc))


def _parse_registration_snapshot(snapshot_date: Optional[str], basis: Optional[str],
                                 received_at: Optional[datetime], user
                                 ) -> Optional[Dict[str, Any]]:
    """The optional snapshot date given at registration, validated, or None.

    Both or neither. Every refusal is a 422 raised BEFORE the bytes are
    preserved or a job exists. The checks are `snapshot_date`'s own, shared
    with the snapshot-date route; the date format is strict here (no time
    part, nothing truncated).
    """
    raw_date = (snapshot_date or "").strip()
    raw_basis = (basis or "").strip()
    if not raw_date and not raw_basis:
        return None
    if not raw_date:
        raise HTTPException(422, "snapshot_date_basis was given without snapshot_date.")
    try:
        value = sd.parse_strict_iso_date(raw_date)
        clean_basis = sd.validate_snapshot_date(value, raw_basis, received=received_at)
    except sd.SnapshotDateRefused as exc:
        raise HTTPException(422, str(exc))
    return sd.registration_carrier(
        snapshot_date=value, basis=clean_basis,
        recorded_by=getattr(user, "email", None),
        actor_role=getattr(user, "role", None))


def _as_uuid(value) -> Optional[uuid.UUID]:
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _iso(value) -> Optional[str]:
    """ISO-8601 with an explicit offset. Naive datetimes in this codebase are
    UTC by construction (`datetime.utcnow()` writers, e.g. rce_issues.created_at)
    and are labelled so; a browser given an offset-less value parses it as
    local time, which showed a 4-hour skew on the exception ledger (QA-010)."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return value


def _utc_naive(value) -> datetime:
    """A sortable key across tz-aware (traceability) and naive-UTC (legacy) rows.

    Accepts a datetime or an ISO-8601 string (the traceability `to_dict()`
    payloads carry strings); anything unparseable sorts first rather than
    failing the whole audit view.
    """
    if value is None:
        return datetime.min
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return datetime.min
    if not isinstance(value, datetime):
        return datetime.min
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


# ═══ registration ════════════════════════════════════════════════════════════

@router.post("/official-deliveries", status_code=202,
             summary="Register an official ONC/RCE delivery (asynchronous)")
async def register_official_delivery(
    request: Request,
    response: Response,
    file: UploadFile = File(..., description="The official delivery file."),
    delivery_period: Optional[str] = Form(
        None, description="The period this delivery covers, e.g. 'September 2026'."),
    source: Optional[str] = Form(
        None, description="Who it came from, e.g. 'ONC/RCE'."),
    received_date: Optional[str] = Form(
        None, description="ISO date the delivery was RECEIVED."),
    government_reference: Optional[str] = Form(
        None, description="Optional Government reference or transmittal id."),
    notes: Optional[str] = Form(None),
    delimiter: Optional[str] = Form(
        None, description="Declare the delimiter explicitly: pipe, comma or "
                          "tab. Omit to detect."),
    snapshot_date: Optional[str] = Form(
        None, description="Optional. ISO date (YYYY-MM-DD) the publisher's extract "
                          "represents (population date). Requires snapshot_date_basis. "
                          "Recorded on the delivery before its first quality run."),
    snapshot_date_basis: Optional[str] = Form(
        None, max_length=2000,
        description="What establishes the snapshot date: transmittal, publisher "
                    "statement, file provenance note. Required with snapshot_date."),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(DATA_OPERATIONS_ROLE)),
):
    """Accept a delivery for processing and return a receipt. HTTP 202.

    OPTIONAL SNAPSHOT DATE. `snapshot_date` + `snapshot_date_basis` may be given
    here so the delivery's population date is on the intake BEFORE the first
    quality run, instead of being recorded afterwards and needing a second run.
    Both or neither; validated by the same checks as the snapshot-date route
    (`snapshot_date.validate_snapshot_date`) before anything is preserved; a
    refused value is a 422 and leaves no trace. Omitted, registration is exactly
    what it was.

    WHAT HAPPENS SYNCHRONOUSLY, AND WHY EACH PART MUST
      1. Security scan the bytes. A malicious payload must never be written or
         parsed, and a scan that happened later would happen after the file was
         already on disk.
      2. Refuse a binary container. Area 1 is append-only, so a mis-parsed .xlsx
         could never be removed once its rows landed. Refused here it leaves no
         trace at all, which is correct — it was never a delivery.
      3. Preserve the original bytes, unmodified, to immutable storage. This is
         a file write; it is fast even for a 100K-row delivery, and doing it now
         means the evidence exists before anything else can go wrong.
      4. Create the job row and return.
      5. Write the three instant stage events - REGISTERED, RECEIPT_PRESERVED,
         SHA256 - so the timeline starts at the route, not at the worker.
         Non-fatal: a delivery is not refused because its timeline could not be
         written; the gap is logged.

    Everything after that — parse, quality, curation, promotion, verification,
    reconciliation — belongs to the background worker. The browser is not asked
    to hold a connection open across it.

    THE RESPONSE IS A RECEIPT, NOT AN OUTCOME. It names the job to watch. The
    delivery has been ACCEPTED for processing; whether it processes cleanly is
    what the detail endpoint is for.
    """
    from app.api.routes import _scan_upload_or_reject
    from app.tefca_registry.rce import delivery_jobs as jobs
    from app.tefca_registry.rce.intake import (NotADelimitedFile,
                                               preserve_original,
                                               reject_if_binary)

    raw = await file.read()
    if not raw:
        raise HTTPException(422, "The uploaded file is empty.")

    extension = ((file.filename or "").rsplit(".", 1)[-1].lower()
                 if "." in (file.filename or "") else "csv")
    await _scan_upload_or_reject(db, user, request, raw, file.filename,
                                 extension, "rce_delivery")

    try:
        reject_if_binary(raw, file.filename or "delivery")
    except NotADelimitedFile as exc:
        raise HTTPException(422, str(exc))

    # Validated and normalised BEFORE anything is preserved: a refused receipt
    # timestamp leaves no file, no job and no audit row.
    received = _parse_received(received_date)
    received_at = received.value if received else None
    # The snapshot-date check is given the NORMALISED receipt timestamp (the
    # value that is stored), so the request and the worker compare against the
    # same calendar day.
    registration_snapshot = _parse_registration_snapshot(
        snapshot_date, snapshot_date_basis, received_at, user)
    sha256 = hashlib.sha256(raw).hexdigest()
    storage_path = preserve_original(raw, sha256, file.filename or "delivery")

    declared = {"pipe": "|", "comma": ",", "tab": "\t"}.get(
        (delimiter or "").lower(), delimiter)

    identity = jobs.job_identity(sha256=sha256, delivery_label=delivery_period,
                                 received_date=received_at)
    try:
        job = await jobs.request_job(
            db, identity=identity,
            original_filename=file.filename or "delivery",
            storage_path=storage_path, sha256=sha256,
            file_size_bytes=len(raw),
            registered_by=getattr(user, "email", None) or "SYSTEM",
            delivery_label=delivery_period,
            declared_delimiter=(declared or None),
            received_date=received_at,
            government_reference=government_reference,
            notes=notes, source_name=source,
            # In the job's own INSERT (the one copy that cannot be missing;
            # events and audit rows are written afterwards and are non-fatal):
            # what receipt timestamp was submitted and what is stored, and the
            # snapshot date given at registration. Each key only when given;
            # None when neither was, as before.
            initial_stage_detail=({
                **({receipt_time.STAGE_DETAIL_KEY: received.evidence()}
                   if received else {}),
                **({sd.REGISTRATION_KEY: registration_snapshot}
                   if registration_snapshot else {}),
            } or None))
    except jobs.DeliveryJobConflict as exc:
        raise HTTPException(409, str(exc))

    # `request_job` hands back an EXISTING in-flight job for the same bytes,
    # label and receipt date (a second click, or the loser of a race). If that
    # job was registered with a different snapshot date or basis - or with none -
    # the values in THIS request would be dropped silently. Refuse instead,
    # before any event or audit row is written for this request.
    if not sd.same_registration_snapshot(
            (job.stage_detail or {}).get(sd.REGISTRATION_KEY), registration_snapshot):
        raise HTTPException(409, (
            f"This delivery is already being processed as job {job.id}, registered "
            f"with a different snapshot date or basis (or with none). Nothing was "
            f"changed. Once it has been processed, record the snapshot date with "
            f"POST /api/tefca/rce/deliveries/{{intake_id}}/snapshot-date."))

    await _record_registration_events(db, job, sha256=sha256, size=len(raw),
                                      filename=file.filename or "delivery",
                                      delivery_period=delivery_period,
                                      source=source,
                                      government_reference=government_reference,
                                      registered_by=getattr(user, "email", None))

    await _audit(db, "rce_official_delivery_registered", user, request, {
        "job_id": str(job.id), "sha256": sha256,
        "delivery_period": delivery_period, "source": source,
        "government_reference": government_reference,
        "original_filename": file.filename, "file_size_bytes": len(raw),
        "correlation_id": request_context.correlation_id(),
        # Only when a receipt timestamp was stated; otherwise the row is as before.
        **receipt_time.audit_fields(received, job.received_date),
        # Only when given, so a registration without one audits as before.
        **({"snapshot_date": registration_snapshot["snapshot_date"],
            "snapshot_date_basis": registration_snapshot["basis"]}
           if registration_snapshot else {}),
    })

    response.headers["Location"] = f"/api/tefca/rce/delivery-jobs/{job.id}"
    return {
        "accepted": True,
        "job": job.to_dict(),
        "watch": f"/api/tefca/rce/delivery-jobs/{job.id}",
        "detail": f"/api/tefca/rce/delivery-jobs/{job.id}/detail",
        "note": ("The delivery has been accepted and its original bytes "
                 "preserved. Processing runs in the background; poll the job "
                 "or the delivery detail for progress. This response is a "
                 "receipt, not an outcome."),
    }


async def _record_registration_events(db, job, *, sha256: str, size: int,
                                      filename: str, delivery_period, source,
                                      government_reference, registered_by) -> None:
    """REGISTERED, RECEIPT_PRESERVED, SHA256 - once per job, never fatal."""
    from app.tefca_registry.rce import stage_events

    try:
        existing = int((await db.execute(
            select(func.count()).select_from(tm.RceDeliveryStageEvent)
            .where(tm.RceDeliveryStageEvent.job_id == job.id))).scalar() or 0)
        if existing:
            # A second click or a poll that arrived before the first commit was
            # handed the SAME job; its timeline already starts.
            return
        with request_context.bind(job_id=job.id):
            await stage_events.record_instant(
                db, job.id, "REGISTERED", input_count=None,
                detail={"delivery_period": delivery_period, "source": source,
                        "government_reference": government_reference,
                        "registered_by": registered_by,
                        "original_filename": filename})
            await stage_events.record_instant(
                db, job.id, "RECEIPT_PRESERVED",
                detail={"file_size_bytes": size, "storage": "immutable_original"})
            await stage_events.record_instant(
                db, job.id, "SHA256", detail={"sha256": sha256})
    except Exception as exc:  # noqa: BLE001 - the receipt stands; the gap is logged
        logger.warning("registration stage events not written for job %s: %s",
                       job.id, type(exc).__name__, exc_info=True)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass


# ═══ status derivation (lane P preferred, local fallback) ═══════════════════

async def latest_snapshot(db, job_id):
    """The highest-sequence reconciliation snapshot of a job, or None."""
    return (await db.execute(
        select(tm.RceReconciliationSnapshot)
        .where(tm.RceReconciliationSnapshot.job_id == job_id)
        .order_by(tm.RceReconciliationSnapshot.sequence.desc()).limit(1)
    )).scalar_one_or_none()


async def snapshot_history_count(db, job_id) -> int:
    return int((await db.execute(
        select(func.count()).select_from(tm.RceReconciliationSnapshot)
        .where(tm.RceReconciliationSnapshot.job_id == job_id))).scalar() or 0)


async def status_for_job(db, job) -> Dict[str, Any]:
    """`{processing_outcome, review_state, ...}` for one job.

    Prefers `delivery_jobs.status_for_job` (lane P) when it exists and returns
    the expected shape; otherwise derives the two axes here from the same
    persisted evidence with `status_model`. The result names which path ran.
    """
    try:
        from app.tefca_registry.rce import delivery_jobs as jobs
        derive = getattr(jobs, "status_for_job", None)
        if derive is not None:
            result = await derive(db, job)
            if isinstance(result, dict) and result.get("processing_outcome") \
                    and result.get("review_state"):
                result.setdefault("derived_by", "delivery_jobs.status_for_job")
                return result
    except Exception as exc:  # noqa: BLE001 - fall back, but say so
        logger.info("delivery_jobs.status_for_job unavailable (%s); using fallback",
                    type(exc).__name__, exc_info=True)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
    return await _fallback_status(db, job)


async def _fallback_status(db, job) -> Dict[str, Any]:
    """Two-axis status from the traceability tables, via status_model only."""
    from app.tefca_registry.rce import dispositions, identifier_decisions, stage_events

    events = await stage_events.timeline(db, job.id)
    summary = stage_events.summarise(events)
    # Freshness first, then the snapshot it qualifies (see the detail route).
    from app.tefca_registry.rce import disposition_followups as _followups
    disposition_processing = await _followups.summary(db, job.source_intake_id)
    snapshot = await latest_snapshot(db, job.id)
    snapshot_dict = snapshot.to_dict() if snapshot is not None else None

    unresolved = conflicts = unexplained = 0
    review: Dict[str, int] = {}
    intake_id = job.source_intake_id
    if intake_id is not None:
        unresolved = await _unresolved_findings(db, intake_id)
        conflicts = await identifier_decisions.unresolved_for_intake(db, intake_id)
        if snapshot is not None:
            unexplained = await dispositions.records_without_disposition(db, intake_id)
        review = await _review_counts(db, intake_id)

    outcome = status_model.processing_outcome(
        job_state=job.state, job_stage=job.stage,
        failed_stage=summary["failed_stage"], error_reason=job.error_reason,
        snapshot=snapshot_dict,
        stages_completed=summary["completed_stages"] or None,
        unresolved_findings=unresolved, unresolved_conflicts=conflicts,
        unexplained_records=unexplained)
    review_state = status_model.review_state(
        outcome_code=outcome["code"],
        snapshot_passed=bool(snapshot_dict and snapshot_dict.get("passed")),
        adjudication_open=outcome.get("adjudication_open"),
        **review)
    return {"processing_outcome": outcome, "review_state": review_state,
            "derived_by": "delivery_routes._fallback_status",
            "snapshot": snapshot_dict, "timeline_summary": summary,
            "disposition_processing": disposition_processing}


async def _unresolved_findings(db, intake_id) -> int:
    """Open HIGH/CRITICAL findings of the current run."""
    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce.exception_ledger import OPEN_RESOLUTIONS
    from app.tefca_registry.rce.run_selection import current_issues_filter

    return int((await db.execute(
        select(func.count()).select_from(m.RceIssue).where(
            current_issues_filter(intake_id),
            m.RceIssue.severity.in_(("HIGH", "CRITICAL")),
            m.RceIssue.resolution.in_(OPEN_RESOLUTIONS)))).scalar() or 0)


async def _review_counts(db, intake_id) -> Dict[str, int]:
    """Where the humans are, from review_records tied to the delivery.

    A case is tied through its immutable source record first, then an explicit
    legacy delivery stamp. Shared entities never identify a delivery.
    QA in progress is not derivable from the
    record alone and is reported as zero here; lane P's `status_for_job` reads
    the QA gate events for it.
    """
    # THIS delivery's cases only: the ones created against it (the DQ bridge
    # and the review cycle both stamp `source_intake_id`). Before 2026-09-20
    # a second disjunct also counted every case for any ENTITY the delivery
    # contains — cases from other deliveries, fixtures and the priority queue
    # — which is how a 50-record delivery reported 55 open items (QA-039,
    # QA-V03). The breakdown by queue source is what the overview labels.
    rows = (await db.execute(text("""
        SELECT
          coalesce(r.verification_results->>'queue_source', 'unknown') AS queue_source,
          count(*) FILTER (WHERE assigned_to_user_id IS NULL AND reviewer_resolution IS NULL
                             AND reportable_at IS NULL) AS open_items,
          count(*) FILTER (WHERE assigned_to_user_id IS NOT NULL AND reviewer_resolution IS NULL
                             AND reportable_at IS NULL) AS claimed_items,
          count(*) FILTER (WHERE reviewer_resolution IS NOT NULL AND reportable_at IS NULL)
                             AS qa_pending,
          count(*) FILTER (WHERE reportable_at IS NOT NULL) AS qa_approved
        FROM review_records r
        LEFT JOIN rce_source_records s ON s.id = r.source_record_id
        WHERE coalesce(s.source_intake_id::text, r.verification_results->>'source_intake_id') = :i
        GROUP BY 1"""),
        {"i": str(intake_id)})).all()
    out = {"open_work_items": 0, "claimed_work_items": 0, "qa_pending": 0,
           "qa_approved": 0, "open_breakdown": {}}
    for row in rows:
        out["open_work_items"] += int(row.open_items or 0)
        out["claimed_work_items"] += int(row.claimed_items or 0)
        out["qa_pending"] += int(row.qa_pending or 0)
        out["qa_approved"] += int(row.qa_approved or 0)
        if int(row.open_items or 0):
            out["open_breakdown"][row.queue_source] = int(row.open_items or 0)
    return out


# ═══ job list and single job ═════════════════════════════════════════════════

@router.get("/delivery-jobs", summary="Recent official delivery registrations")
async def list_delivery_jobs(
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    state: Optional[str] = Query(None, description="QUEUED|RUNNING|SUCCEEDED|FAILED"),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    """Each item carries the two-axis status, derived for the whole page in a
    bounded number of grouped queries (`delivery_jobs.status_for_jobs`), so
    the cost is a constant per page, never a multiple of `limit` and never a
    function of the table. `total` is the count of jobs matching `state`."""
    from app.tefca_registry.rce import delivery_jobs as jobs
    from app.tefca_registry.rce.delivery_job_model import RceDeliveryJob

    rows = await jobs.list_jobs(db, limit=limit, state=state, offset=offset)
    count_stmt = select(func.count()).select_from(RceDeliveryJob)
    if state:
        count_stmt = count_stmt.where(RceDeliveryJob.state == state)
    total = int((await db.execute(count_stmt)).scalar() or 0)
    derived: List[Optional[Dict[str, Any]]] = [None] * len(rows)
    if rows:
        try:
            derived = list(await jobs.status_for_jobs(db, rows))
        except Exception as exc:  # noqa: BLE001 - a status failure must not empty the list
            logger.info("status for the delivery job page unavailable: %s",
                        type(exc).__name__, exc_info=True)
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
    items = []
    for row, status in zip(rows, derived):
        item = row.to_dict()
        item["processing_outcome"] = status.get("processing_outcome") if status else None
        item["review_state"] = status.get("review_state") if status else None
        items.append(item)
    return {"items": items, "count": len(items), "total": total,
            "limit": limit, "offset": offset}


@router.get("/delivery-jobs/{job_id}", summary="One registration, and its progress")
async def get_delivery_job(
    job_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    """Poll this. Reads only — polling must never start or restart work."""
    from app.tefca_registry.rce import delivery_jobs as jobs

    if _as_uuid(job_id) is None:
        raise HTTPException(404, f"No delivery job {job_id}")
    job = await jobs.get_job(db, _as_uuid(job_id))
    if job is None:
        raise HTTPException(404, f"No delivery job {job_id}")
    return job.to_dict()


# ═══ resolution: job id first, intake id second ══════════════════════════════

async def resolve_job(db, ident: str):
    """(job, resolved_from) or an HTTP response.

    job id -> "job_id"; intake id with exactly one job -> "intake_id"; an
    intake with several jobs -> 409 with the candidates; nothing -> 404.
    """
    from app.tefca_registry.rce.delivery_job_model import RceDeliveryJob

    ident_uuid = _as_uuid(ident)
    if ident_uuid is None:
        raise HTTPException(404, f"No delivery job or delivery {ident}")
    job = await db.get(RceDeliveryJob, ident_uuid)
    if job is not None:
        return job, "job_id"
    candidates = (await db.execute(
        select(RceDeliveryJob).where(RceDeliveryJob.source_intake_id == ident_uuid)
        .order_by(RceDeliveryJob.created_at.desc()))).scalars().all()
    if len(candidates) == 1:
        return candidates[0], "intake_id"
    if not candidates:
        raise HTTPException(404, f"No delivery job or delivery {ident}")
    return create_error_response(
        409, f"Delivery {ident} was processed by {len(candidates)} jobs; name one.",
        "CONFLICT", extra={"candidates": [
            {"job_id": str(c.id), "state": c.state, "stage": c.stage,
             "created_at": _iso(c.created_at), "attempt_count": c.attempt_count}
            for c in candidates]}), None


# ═══ the detail ══════════════════════════════════════════════════════════════

@router.get("/delivery-jobs/{job_id}/detail",
            summary="Everything about one delivery, keyed by job (or intake) id")
async def delivery_job_detail(
    job_id: str,
    include: Optional[str] = Query(
        None,
        description="Comma-separated heavy blocks to compute inline: 'audit', "
                    "'lineage', 'records'. Omitted by default (QA108-20260927-002): the "
                    "audit count ILIKE-scans the full registry audit table and "
                    "lineage counts entity versions across every promoted "
                    "entity, which together pushed this endpoint to 11-16 s on "
                    "the 24,589-record delivery - and BOTH tabs fetch their "
                    "own dedicated endpoints anyway. Availability still "
                    "reports these blocks honestly; only the inline payload "
                    "is deferred."),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    from app.tefca_registry.rce import dispositions, identifier_decisions, stage_events
    from app.tefca_registry.rce import models as m

    included = {p.strip().lower() for p in (include or "").split(",") if p.strip()}
    unknown = included - {"audit", "lineage", "records"}
    if unknown:
        raise HTTPException(422, f"unknown include block(s): {', '.join(sorted(unknown))}")

    resolved = await resolve_job(db, job_id)
    if resolved[1] is None:
        return resolved[0]  # the 409 response
    job, resolved_from = resolved
    reviewer_ok = role_at_least(user, EVIDENCE_ROLE)

    intake = None
    if job.source_intake_id is not None:
        intake = await db.get(m.RceSourceIntake, job.source_intake_id)

    # Captured now, not re-read from `job`/`intake` later: _verification_block
    # below rolls back the session on a caught exception, and
    # AsyncSession.rollback() expires every attribute of every tracked
    # instance regardless of expire_on_commit. A later bare (non-awaited)
    # attribute access on an expired instance asks the ORM to reload it,
    # which needs a greenlet bridge that only exists inside an active
    # `await`, and raises MissingGreenlet instead (run 35169275292: 503 on
    # every delivery, reproduced live and root-caused via container logs).
    # Every block called after _verification_block must use these captured
    # values instead of reading `job`/`intake` attributes directly.
    job_id = job.id
    job_state = job.state
    intake_id = intake.id if intake is not None else None

    # Pre-read every job/intake attribute the fan-out tasks need, so no task
    # can trigger a lazy load on the REQUEST session from inside the gather.
    received = job.records_received
    if received is None and intake is not None:
        received = intake.record_count
    records_declared = intake.record_count if intake is not None else None
    records_processed = job.records_processed

    # ── Fan-out (QA108-20260927-002, second pass). The blocks below are
    # independent reads over 24,589-record evidence tables; run sequentially
    # on the one request session they cost 12-15 s wall-clock (measured on
    # DEV after the audit/lineage deferral). Each task now runs on ITS OWN
    # short-lived session, bounded by a module semaphore so two concurrent
    # detail views stay inside the engine pool (5 + 10 overflow). The
    # request session is NOT used inside the gather. Content is unchanged —
    # the same helpers, the same rows, the same answers, concurrently.
    from app.core.database import async_session_maker

    async def _own_session(fn, *args):
        async with _DETAIL_FANOUT:
            async with async_session_maker() as s:
                return await fn(s, *args)

    async def _status_task(s):
        return await status_for_job(s, job)

    async def _snapshot_pair(s):
        # The snapshot is selected ONCE: the row displayed and the row the
        # attribution describes are the same object, so a snapshot persisted
        # while this request runs cannot make the two blocks name different
        # sequences. The attribution's live read comes last: if it fails,
        # nothing reads this session after it.
        snap = await latest_snapshot(s, job_id)
        history = await snapshot_history_count(s, job_id)
        return snap, history, await _attribution_of(s, snap)

    async def _attribution_of(s, snap):
        # ADDITIVE (2026-11-26): which evaluation the snapshot shown below is, and
        # what a live read finds now. A failure is reported in the block and
        # never fails the page.
        if intake_id is None:
            return None
        from app.tefca_registry.rce import reconciliation as _recon
        try:
            return await _recon.status_attribution(s, intake_id, snapshot=snap)
        except Exception as exc:  # noqa: BLE001 - reported, never hidden
            logger.warning("reconciliation status attribution unavailable: %s",
                           type(exc).__name__, exc_info=True)
            return {"status_source": "unavailable", "passed_now": None,
                    "error_class": type(exc).__name__,
                    "statement": ("The live read that qualifies the stored snapshot "
                                  "could not be made; whether the delivery passes "
                                  "now is not established by this read.")}

    fanout = [
        _own_session(stage_events.timeline, job_id),
        _own_session(_status_task),
        _own_session(_snapshot_pair),
        _own_session(_reports, job_id),
        _own_session(_verification_block, intake, job),
    ]
    exceptions_idx = None
    if reviewer_ok and intake is not None:
        exceptions_idx = len(fanout)
        fanout.append(_own_session(_exceptions_block, intake_id))
    # Read BEFORE the snapshot it qualifies. Read after, a decision that
    # completed in between would label an OLDER snapshot "current"; read
    # first, the worst case is a newer snapshot shown as "not current" until
    # the next refresh.
    from app.tefca_registry.rce import disposition_followups as _followups
    disposition_processing = await _followups.summary(db, intake_id)
    results = await asyncio.gather(*fanout)
    events, status, (snapshot, history_count, attribution), reports, verification = results[:5]
    exceptions_block_value = results[exceptions_idx] if exceptions_idx is not None else None

    summary = stage_events.summarise(events)
    failed_stage = summary["failed_stage"] or (job.stage if job.state == "FAILED" else None)
    snapshot_dict = snapshot.to_dict() if snapshot is not None else None

    job_dict = job.to_dict()
    job_dict["failed_stage"] = failed_stage
    job_dict["remediation_guidance"] = (
        _guidance(failed_stage) if job.state == "FAILED" else None)

    disposition_block = None
    if snapshot is not None:
        # The pipeline persists a NEW snapshot on every disposition (trigger
        # DISPOSITION — verified live 2026-09-27: an authorized disposition at
        # 13:09Z produced snapshot sequence 2 within seconds), so the latest
        # snapshot's evidence IS the current disposition state. Serving it
        # replaces two aggregate scans over the full event view per page view.
        ev = snapshot.source_evidence or {}
        counts = {k: int(v) for k, v in (ev.get("dispositions") or {}).items()
                  if k != "total" and isinstance(v, (int, float))}
        disposition_block = {
            **{k.lower(): v for k, v in counts.items()},
            "total": sum(counts.values()),
            "equation": dispositions.equation(counts, int(received or 0)),
            "unexplained": ev.get("records_without_disposition"),
            "source": "persisted_snapshot",
        }
    elif intake is not None:
        counts = await dispositions.counts_for_intake(db, intake_id)
        disposition_block = {
            **{k.lower(): v for k, v in counts.items()},
            "equation": dispositions.equation(counts, int(received or 0)),
            "unexplained": await dispositions.records_without_disposition(db, intake_id),
        }

    accounted = None
    if snapshot_dict:
        accounted = snapshot_dict["equation"]["accounted"]
    elif disposition_block:
        accounted = disposition_block.get("total")

    counts_block = {
        "records_received": received,
        "records_accounted": accounted,
        "records_processed": records_processed,
        "records_declared": records_declared,
    }
    if disposition_block:
        for key in ("created", "updated", "matched_unchanged", "held", "rejected",
                    "missing_key", "excluded"):
            counts_block[key] = disposition_block.get(key)

    blocks: Dict[str, Any] = {"records": None, "exceptions": None, "lineage": None,
                              "audit": None, "verification": verification,
                              "reports": reports}
    deferred_blocks: list = []
    if reviewer_ok and intake is not None:
        # records joins audit + lineage as deferred-by-default: its three
        # GROUP BY scans over 24,589 source/curated rows serve a summary the
        # Records tab does not read (the tab pages its own endpoint).
        if "records" in included:
            blocks["records"] = await _records_block(db, intake_id)
        else:
            deferred_blocks.append("records")
        blocks["exceptions"] = exceptions_block_value
        # audit + lineage stay None unless explicitly included: their inline
        # summaries duplicate what the Audit History and Changes & Lineage
        # tabs fetch from their own endpoints, at full-table-scan cost.
        if "lineage" in included:
            blocks["lineage"] = await _lineage_block(db, intake_id, identifier_decisions)
        else:
            deferred_blocks.append("lineage")
        if "audit" in included:
            blocks["audit"] = await _audit_block(db, job_id, intake_id)
        else:
            deferred_blocks.append("audit")

    availability = {
        block: _availability(block, job_state=job_state, intake_id=intake_id,
                             reviewer_ok=reviewer_ok,
                             # A deferred block is not an UNAVAILABLE block: the
                             # data exists and its tab endpoint serves it - the
                             # sentinel keeps the availability answer identical
                             # to what computing the block would have said.
                             value=({} if block in deferred_blocks else blocks[block]),
                             snapshot=snapshot_dict)
        for block in ALL_BLOCKS}

    return {
        "resolved_from": resolved_from,
        # Honest deferral marker: these blocks were not computed inline (their
        # tabs fetch dedicated endpoints); pass ?include=audit,lineage to get
        # them in this payload.
        "blocks_deferred": deferred_blocks,
        "job": job_dict,
        "status": {"processing_outcome": status.get("processing_outcome"),
                   "review_state": status.get("review_state"),
                   "derived_by": status.get("derived_by")},
        "counts": counts_block,
        "timeline": events,
        "reconciliation": {
            "snapshot": snapshot_dict, "history_count": history_count,
            # Analyst decisions whose delivery processing has not completed:
            # while any exist the snapshot above predates them (2026-11-18).
            "disposition_processing": disposition_processing,
            "current": bool(disposition_processing.get("reconciliation_current", True)),
            # Which evaluation `snapshot.passed` is, and what a live read finds
            # now (`passed_now`: false = a check fails now; null = not
            # established). `current` above keeps its meaning.
            "attribution": attribution,
        },
        "dispositions": disposition_block,
        "exceptions": blocks["exceptions"],
        "records": blocks["records"],
        "lineage": blocks["lineage"],
        "audit": blocks["audit"],
        "verification": blocks["verification"],
        "reports": blocks["reports"],
        "build": await _build_block(db),
        "correlation": {
            "request_id": request_context.get("request_id"),
            "job_correlation_id": events[0]["correlation_id"] if events else None,
            "job_id": str(job_id),
            "intake_id": str(intake_id) if intake_id is not None else None,
        },
        "availability": availability,
    }


def _guidance(failed_stage: Optional[str]) -> str:
    return REMEDIATION_GUIDANCE.get((failed_stage or "").upper(), GUIDANCE_UNKNOWN)


def _availability(block: str, *, job_state: str, intake_id, reviewer_ok: bool, value,
                  snapshot: Optional[Dict[str, Any]]) -> str:
    if block in REVIEWER_BLOCKS and not reviewer_ok:
        return REQUIRES_REVIEWER
    if intake_id is None:
        if job_state == "QUEUED":
            return NOT_YET
        if job_state == "RUNNING":
            return PROCESSING
        return NEVER_RAN  # failed before Area 1 existed
    if block == "verification":
        if not value:
            return UNAVAILABLE
        state = value.get("state")
        if state == status_model.COVERAGE_NOT_CONFIGURED:
            return NOT_CONFIGURED
        if state == status_model.COVERAGE_IN_PROGRESS:
            return PROCESSING
        if state == status_model.COVERAGE_NOT_RUN:
            return NEVER_RAN
        return AVAILABLE
    if block == "reports":
        return AVAILABLE if value else NOT_YET
    if job_state == "RUNNING" and block in ("exceptions", "lineage"):
        return PROCESSING
    if snapshot and snapshot.get("reconstructed") and block in ("exceptions", "lineage"):
        return RECONSTRUCTED
    return AVAILABLE if value is not None else UNAVAILABLE


async def _build_block(db) -> Dict[str, Any]:
    from app.api.admin_health import migration_revision

    identity = request_context.build_identity()
    return {"git_sha": identity["git_sha"], "build_time": identity["build_time"],
            "version": identity["version"], "environment": identity["environment"],
            "migration_revision": await migration_revision(db)}


async def _reports(db, job_id) -> List[Dict[str, Any]]:
    """Reports for the job, one entry per report id, each VERIFIED against the
    stored report it names (`links_for_job` drops any link whose stored report
    describes another delivery — QA-034) and carrying every registered
    rendering with format, filename, size and checksum (QA-033)."""
    from app.reports.data.delivery_report_links import links_for_job

    links = await links_for_job(db, job_id)
    grouped: Dict[str, Dict[str, Any]] = {}
    for link in links:
        entry = grouped.setdefault(link["report_id"], {
            "report_id": link["report_id"], "report_type": link.get("report_type"),
            "snapshot_id": link.get("snapshot_id"), "generated_at": link.get("generated_at"),
            "generated_by": link.get("generated_by"),
            "template_version": link.get("template_version"),
            "build_sha": link.get("build_sha"), "correlation_id": link.get("correlation_id"),
            "delivery_verified": True, "artifacts": []})
        if link.get("artifact_id"):
            entry["artifacts"].append({
                "id": str(link["artifact_id"]),
                "format": _format_word(link.get("content_type")),
                "content_type": link.get("content_type"),
                "filename": f"delivery-report-{link['report_id']}."
                            f"{_format_word(link.get('content_type'))}",
                "size_bytes": link.get("size_bytes"),
                "sha256": link.get("file_sha256"),
                "artifact_version": link.get("artifact_version"),
                "storage_backend": link.get("storage_backend"),
                "durable": link.get("durable"),
                "status": "registered" if link.get("file_sha256") else "unregistered",
            })
    return list(grouped.values())


def _format_word(content_type: Optional[str]) -> str:
    return {"text/html": "html", "text/csv": "csv", "application/pdf": "pdf",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
            }.get(content_type or "", "file")


async def _verification_block(db, intake, job) -> Dict[str, Any]:
    from app.tefca_registry.rce import verification_coverage as vc

    try:
        if intake is None:
            return vc.empty_coverage(
                reason="No Area 1 intake exists for this job, so no entity was eligible.")
        return await vc.coverage_for_intake(db, intake.id, job=job)
    except Exception as exc:  # noqa: BLE001 - one panel, not the page
        logger.info("verification coverage unavailable: %s", type(exc).__name__,
                    exc_info=True)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {}


async def _records_block(db, intake_id) -> Dict[str, Any]:
    from app.tefca_registry.rce import models as m

    by_parse = (await db.execute(
        select(m.RceSourceRecord.parse_status, func.count())
        .where(m.RceSourceRecord.source_intake_id == intake_id)
        .group_by(m.RceSourceRecord.parse_status))).all()
    by_promotion = (await db.execute(
        select(m.RceSourceRecord.promotion_status, func.count())
        .where(m.RceSourceRecord.source_intake_id == intake_id)
        .group_by(m.RceSourceRecord.promotion_status))).all()
    by_curated = (await db.execute(
        select(m.RceCuratedRecord.record_status, func.count())
        .where(m.RceCuratedRecord.source_intake_id == intake_id)
        .group_by(m.RceCuratedRecord.record_status))).all()
    return {
        "source_records": sum(int(n) for _, n in by_parse),
        "by_parse_status": {str(k): int(n) for k, n in by_parse},
        "by_promotion_status": {str(k): int(n) for k, n in by_promotion},
        "curated_by_status": {str(k): int(n) for k, n in by_curated},
        "endpoints": {
            "records": f"/api/tefca/rce/deliveries/{intake_id}/records",
            "curated": f"/api/tefca/rce/deliveries/{intake_id}/curated",
            "dispositions": f"/api/tefca/rce/deliveries/{intake_id}/dispositions",
        },
    }


async def _exceptions_block(db, intake_id) -> Dict[str, Any]:
    from app.tefca_registry.rce.exception_ledger import totals_for_intake

    totals = await totals_for_intake(db, intake_id)
    totals["endpoint"] = f"/api/tefca/rce/deliveries/{intake_id}/exceptions"
    return totals


async def _lineage_block(db, intake_id, identifier_decisions) -> Dict[str, Any]:
    unresolved = await identifier_decisions.unresolved_for_intake(db, intake_id)
    recent = (await db.execute(
        select(tm.TefcaIdentifierDecisionEvent)
        .where(tm.TefcaIdentifierDecisionEvent.intake_id == intake_id)
        .order_by(tm.TefcaIdentifierDecisionEvent.decided_at.desc()).limit(20)
    )).scalars().all()
    versions = int((await db.execute(text("""
        SELECT count(*) FROM tefca_entity_versions v
        WHERE v.entity_id IN (SELECT canonical_entity_id FROM rce_curated_records
                              WHERE source_intake_id = CAST(:i AS uuid)
                                AND canonical_entity_id IS NOT NULL)"""),
        {"i": str(intake_id)})).scalar() or 0)
    return {"unresolved_identifier_conflicts": unresolved,
            "recent_identifier_decisions": [r.to_dict() for r in recent],
            "entity_versions": versions}


async def _audit_block(db, job_id, intake_id) -> Dict[str, Any]:
    from app.models.database import AuditLog
    from app.tefca_registry import models as reg

    ids = [str(job_id), str(intake_id)]
    registry = int((await db.execute(
        select(func.count()).select_from(reg.TefcaRegAuditLog).where(or_(
            cast(reg.TefcaRegAuditLog.metadata_, Text).ilike(f"%{ids[0]}%"),
            cast(reg.TefcaRegAuditLog.metadata_, Text).ilike(f"%{ids[1]}%"))))).scalar() or 0)
    platform = int((await db.execute(
        select(func.count()).select_from(AuditLog).where(or_(
            AuditLog.resource_id.in_(ids), AuditLog.correlation_id == ids[0])))).scalar() or 0)
    disposition_events = int((await db.execute(
        select(func.count()).select_from(tm.RceDispositionEvent)
        .where(tm.RceDispositionEvent.intake_id == intake_id))).scalar() or 0)
    return {"registry_audit_rows": registry, "platform_audit_rows": platform,
            "disposition_events": disposition_events,
            "endpoint": f"/api/tefca/rce/deliveries/{intake_id}/audit"}


# ═══ timeline ════════════════════════════════════════════════════════════════

@router.get("/delivery-jobs/{job_id}/timeline", summary="Every stage attempt of one job")
async def delivery_job_timeline(
    job_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    from app.tefca_registry.rce import stage_events

    resolved = await resolve_job(db, job_id)
    if resolved[1] is None:
        return resolved[0]
    job, resolved_from = resolved
    events = await stage_events.timeline(db, job.id)
    summary = stage_events.summarise(events)
    return {"job_id": str(job.id), "resolved_from": resolved_from,
            "intake_id": str(job.source_intake_id) if job.source_intake_id else None,
            "state": job.state, "stage": job.stage, "events": events,
            "summary": {"failed_stage": summary["failed_stage"],
                        "completed_stages": summary["completed_stages"],
                        "attempts": summary["attempts"]},
            "correlation": {"request_id": request_context.get("request_id")}}


# ═══ dashboard (kept) ════════════════════════════════════════════════════════

@router.get("/deliveries/{intake_id}/dashboard",
            summary="The operational view of one delivery")
async def delivery_dashboard_route(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    """Status, counts, per-stage state and what may be done next — in one call.

    Every number is measured: the counts come from reconciliation recomputing
    the populations from the rows, and the statuses are the delivery's own
    CLEAN / CORRECTED / HELD / REJECTED vocabulary.
    """
    from app.tefca_registry.rce.delivery_dashboard import delivery_dashboard

    if _as_uuid(intake_id) is None:
        raise HTTPException(404, f"No delivery {intake_id}")
    result = await delivery_dashboard(db, _as_uuid(intake_id))
    if not result:
        raise HTTPException(404, f"No delivery {intake_id}")
    return result


# ═══ dispositions ════════════════════════════════════════════════════════════

async def _intake_or_404(db, intake_id: str):
    from app.tefca_registry.rce import models as m

    intake_uuid = _as_uuid(intake_id)
    intake = await db.get(m.RceSourceIntake, intake_uuid) if intake_uuid else None
    if intake is None:
        raise HTTPException(404, f"No delivery {intake_id}")
    return intake


@router.get("/deliveries/{intake_id}/dispositions",
            summary="Current disposition of every delivered line")
async def list_dispositions_route(
    intake_id: str,
    disposition: Optional[str] = Query(None, description="|".join(tm.DISPOSITIONS)),
    source_row: Optional[int] = Query(None, ge=1),
    entity_name: Optional[str] = Query(None, max_length=200),
    npi: Optional[str] = Query(None, max_length=40),
    severity: Optional[str] = Query(
        None, max_length=80, description="Keep records with a finding of this severity "
        "(comma-separated; HIGH,CRITICAL)."),
    resolution: Optional[str] = Query(
        None, max_length=120, description="Keep records with a finding in this state "
        "(comma-separated; UNDECIDED = OPEN, PROPOSED, UNDER_REVIEW)."),
    rule_code: Optional[str] = Query(None, max_length=40),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    """`total` counts RECORDS. The finding filters keep a record when one of its
    current-run findings matches all of them; each row carries its own finding
    counts, hold reasons (rule codes), NPI lineage state and review linkage."""
    from app.tefca_registry.rce.exception_ledger import list_dispositions

    intake = await _intake_or_404(db, intake_id)
    try:
        rows, total = await list_dispositions(
            db, intake.id, disposition=disposition, source_row=source_row,
            entity_name=entity_name, npi=npi, severity=severity,
            resolution=resolution, rule_code=rule_code, enrich=True,
            limit=limit, offset=offset)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {"intake_id": str(intake.id), "items": rows, "count": len(rows),
            "total": total, "unit": "records", "offset": offset, "limit": limit}


async def _open_consistent_snapshot():
    """A DEDICATED connection in a `REPEATABLE READ, READ ONLY` transaction,
    plus an `AsyncSession` bound to it, for one CSV export (2026-10-03).

    Why not the request's shared `db` session: Postgres requires `SET
    TRANSACTION ISOLATION LEVEL` to be a transaction's first statement, and
    by the time a route body runs, `require_role` has already queried the
    user row on that session. A fresh connection's first statement genuinely
    is this one, so the row count registered up front and the rows read
    afterwards are guaranteed to come from the IDENTICAL snapshot — not
    "probably consistent because the tables are append-only". The caller
    closes both in a `finally` (`_close_consistent_snapshot`); the
    connection is never reused for anything else.
    """
    from app.core.database import engine

    conn = await engine.connect()
    await conn.execution_options(isolation_level="REPEATABLE READ")
    await conn.execute(text("SET TRANSACTION READ ONLY"))
    session = AsyncSession(bind=conn, expire_on_commit=False)
    return conn, session


async def _close_consistent_snapshot(conn, session) -> None:
    try:
        await session.close()
    finally:
        try:
            await conn.rollback()
        finally:
            await conn.close()


class _CsvExportManifest:
    """The registered facts of one CSV export (2026-10-03): the logical row
    count the consistent-snapshot transaction counted up front, and the byte
    count and SHA-256 of exactly what was sent — computed incrementally as
    chunks are emitted, never by buffering the export to hash it. Logged once
    under `csv_export_manifest`, keyed by the `X-Export-Id` response header,
    with `row_count_reconciles` so a snapshot inconsistency (or a caller's
    `limit` truncating a bounded export) is recorded rather than assumed away.
    Row grains per route: `CSV_ROW_GRAINS.md`."""

    def __init__(self, *, route: str, intake_id, registered_row_count: int, **facts: Any):
        import hashlib

        self.export_id = str(uuid.uuid4())
        self.route = route
        self.intake_id = str(intake_id)
        self.registered_row_count = int(registered_row_count)
        self.facts = facts
        self._digest = hashlib.sha256()
        self.byte_count = 0
        self.streamed_rows = 0

    def emit(self, chunk: str) -> str:
        encoded = chunk.encode("utf-8")
        self._digest.update(encoded)
        self.byte_count += len(encoded)
        return chunk

    def row(self, chunk: str) -> str:
        self.streamed_rows += 1
        return self.emit(chunk)

    def log(self) -> None:
        logger.info(
            "csv_export_manifest",
            extra={"export_id": self.export_id, "route": self.route,
                   "intake_id": self.intake_id,
                   "registered_row_count": self.registered_row_count,
                   "streamed_row_count": self.streamed_rows,
                   "row_count_reconciles": self.registered_row_count == self.streamed_rows,
                   "byte_count": self.byte_count, "sha256": self._digest.hexdigest(),
                   **self.facts})

    def headers(self, filename: str, **extra: str) -> Dict[str, str]:
        from app.reports.routes import download_headers

        return download_headers(filename, extra={
            "X-Returned-Rows": str(self.registered_row_count),
            "X-Export-Id": self.export_id, **extra})


@router.get("/deliveries/{intake_id}/dispositions.csv",
            summary="Record-level dispositions as CSV")
async def dispositions_csv_route(
    intake_id: str,
    disposition: Optional[str] = Query(None),
    source_row: Optional[int] = Query(None, ge=1),
    entity_name: Optional[str] = Query(None, max_length=200),
    npi: Optional[str] = Query(None, max_length=40),
    limit: int = Query(50000, ge=1, le=200000),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    """One row per received source line with its current disposition (see
    `CSV_ROW_GRAINS.md`). Count and rows are read in one consistent
    snapshot; `X-Total-Rows` is the count over the identical predicate,
    `X-Returned-Rows` the rows written — they differ only when `limit`
    truncates, and the manifest then records `row_count_reconciles=false`."""
    from app.tefca_registry.rce.exception_ledger import (dispositions_csv,
                                                          list_dispositions)

    intake = await _intake_or_404(db, intake_id)
    conn, snap = await _open_consistent_snapshot()
    try:
        rows, total = await list_dispositions(
            snap, intake.id, disposition=disposition, source_row=source_row,
            entity_name=entity_name, npi=npi, limit=limit, offset=0)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    finally:
        await _close_consistent_snapshot(conn, snap)
    body = dispositions_csv(rows)
    manifest = _CsvExportManifest(route="dispositions.csv", intake_id=intake.id,
                                  registered_row_count=total, limit=limit,
                                  filtered=bool(disposition or source_row or entity_name or npi))
    manifest.emit(body)
    manifest.streamed_rows = len(rows)
    manifest.log()
    return Response(
        content=body, media_type="text/csv; charset=utf-8",
        headers=manifest.headers(f"dispositions-{intake.id}.csv",
                                 **{"X-Total-Rows": str(total), "X-Returned-Rows": str(len(rows))}))


@router.get("/deliveries/{intake_id}/exception-records.csv",
            summary="Per-record exception export (one row per source record)")
async def exception_records_csv_route(
    intake_id: str,
    scope: str = Query("held", description="held | all-with-findings"),
    limit: int = Query(50000, ge=1, le=50000),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    """READ-ONLY. One row per SOURCE RECORD (not per finding): submitted and
    curated name/NPI, whether the NPI change is applied or only proposed, the
    hold reason with rule codes, finding ids, severity and state counts, and
    review linkage. `scope=held` is the records whose current disposition is
    HELD; `all-with-findings` is every record with at least one current-run
    finding. Grain: `CSV_ROW_GRAINS.md`."""
    from app.tefca_registry.rce.exception_ledger import (exception_records_csv,
                                                          list_dispositions)

    wanted = scope.strip().lower()
    if wanted not in ("held", "all-with-findings"):
        raise HTTPException(422, "scope must be 'held' or 'all-with-findings'")
    intake = await _intake_or_404(db, intake_id)
    job_id = await _job_id_for_intake(db, intake.id)
    conn, snap = await _open_consistent_snapshot()
    try:
        rows, total = await list_dispositions(
            snap, intake.id, disposition="HELD" if wanted == "held" else None,
            has_findings=(wanted != "held"), enrich=True, limit=limit, offset=0)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    finally:
        await _close_consistent_snapshot(conn, snap)
    body = exception_records_csv(rows, job_id=job_id, intake_id=str(intake.id))
    manifest = _CsvExportManifest(route="exception-records.csv", intake_id=intake.id,
                                  registered_row_count=total, limit=limit, scope=wanted)
    manifest.emit(body)
    manifest.streamed_rows = len(rows)
    manifest.log()
    return Response(
        content=body, media_type="text/csv; charset=utf-8",
        headers=manifest.headers(f"exception-records-{wanted}-{intake.id}.csv",
                                 **{"X-Total-Rows": str(total), "X-Returned-Rows": str(len(rows))}))


async def _job_id_for_intake(db, intake_id) -> Optional[str]:
    from app.tefca_registry.rce.exception_ledger import _job_for_intake

    job = await _job_for_intake(db, intake_id)
    return str(job) if job else None


@router.get("/deliveries/{intake_id}/findings.csv",
            summary="Every finding of the current quality run, as a streamed CSV")
async def findings_csv_route(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    """The client-report's Findings section (section 5) caps its inline table
    at `_FINDINGS_ROW_CAP` (first 100, open HIGH/CRITICAL first) — this route
    is the full, per-finding detail the report points readers to, streamed
    row-by-row so a delivery with many findings never holds them all in
    memory at once (same pattern as verification-coverage's CSV export)."""
    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce import run_selection

    intake = await _intake_or_404(db, intake_id)
    scope = run_selection.current_issues_filter(intake.id)

    # Consistent snapshot between the COUNT and the stream (2026-10-03): the
    # dedicated connection stays open across the streamed rows and is closed
    # in the generator's `finally`, after the SAME snapshot served both.
    conn, snap = await _open_consistent_snapshot()
    try:
        row_count = int((await snap.execute(
            select(func.count()).select_from(m.RceIssue).where(scope))).scalar() or 0)
    except Exception:
        await _close_consistent_snapshot(conn, snap)
        raise
    manifest = _CsvExportManifest(route="findings.csv", intake_id=intake.id,
                                  registered_row_count=row_count)

    import csv
    import io

    from fastapi.responses import StreamingResponse

    async def _rows():
        buf = io.StringIO()
        writer = csv.writer(buf)
        try:
            writer.writerow(["issue_code", "line_number", "source_record_id", "rule_id",
                             "rule_version", "issue_type", "severity", "field_name",
                             "resolution", "correction_authority", "description",
                             "resolved_by", "resolved_at"])
            yield manifest.emit(buf.getvalue())
            stmt = (select(m.RceIssue, m.RceSourceRecord.line_number)
                   .join(m.RceSourceRecord, m.RceSourceRecord.id == m.RceIssue.source_record_id,
                         isouter=True)
                   .where(scope)
                   .order_by(m.RceSourceRecord.line_number, m.RceIssue.rule_id))
            result = await snap.stream(stmt)
            async for issue, line in result:
                buf.seek(0)
                buf.truncate(0)
                writer.writerow(neutralise_row([
                    issue.issue_code, line, str(issue.source_record_id),
                    issue.rule_id, issue.rule_version, issue.issue_type,
                    issue.severity, issue.field_name, issue.resolution,
                    issue.correction_authority, issue.description,
                    issue.resolved_by,
                    issue.resolved_at.isoformat() if issue.resolved_at else ""]))
                yield manifest.row(buf.getvalue())
        finally:
            await _close_consistent_snapshot(conn, snap)
        manifest.log()

    return StreamingResponse(
        _rows(), media_type="text/csv; charset=utf-8",
        headers=manifest.headers(f"findings-{intake.id}.csv"))


@router.get("/deliveries/{intake_id}/identifier-conflicts.csv",
            summary="Every identifier conflict and its current decision, as CSV")
async def identifier_conflicts_csv_route(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    """The client-report's Identifier conflicts section (section 6) caps its
    inline table at `_IDENTIFIER_ROW_CAP` (first 100, unresolved first) —
    this route is the full export. Conflicts are grouped in Python from the
    underlying decision-event ledger (the same logic the report's own data
    layer uses, `_identifiers`), so unlike `findings.csv` this is not a true
    streaming export — acceptable at this scale for the same reason
    `dispositions.csv` already materialises its full result before writing."""
    from app.tefca_registry.rce import traceability_models as tm

    intake = await _intake_or_404(db, intake_id)
    E = tm.TefcaIdentifierDecisionEvent
    # Count and events in ONE consistent snapshot (2026-10-03): the registered
    # count is `COUNT(DISTINCT (entity_id, identifier_type))` — exactly the
    # pairs the grouping below produces, not the number of events.
    conn, snap = await _open_consistent_snapshot()
    try:
        pairs = select(E.entity_id, E.identifier_type).where(E.intake_id == intake.id).distinct().subquery()
        row_count = int((await snap.execute(select(func.count()).select_from(pairs))).scalar() or 0)
        events = (await snap.execute(
            select(E).where(E.intake_id == intake.id)
            .order_by(E.entity_id, E.identifier_type, E.sequence))).scalars().all()
    finally:
        await _close_consistent_snapshot(conn, snap)
    conflicts: Dict[tuple, Dict[str, Any]] = {}
    for ev in events:
        key = (str(ev.entity_id), ev.identifier_type)
        item = conflicts.setdefault(key, {
            "entity_id": str(ev.entity_id), "identifier_type": ev.identifier_type,
            "submitted_value": ev.submitted_value, "existing_value": ev.existing_value,
            "verified_value": None, "selected_value": None,
            "current_decision": None, "decided_at": None, "actor": None, "reason": None})
        item["current_decision"] = ev.decision
        item["decided_at"] = ev.decided_at.isoformat() if ev.decided_at else ""
        item["actor"] = ev.actor
        item["reason"] = ev.reason
        item["verified_value"] = ev.verified_value or item["verified_value"]
        item["selected_value"] = ev.selected_value

    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["entity_id", "identifier_type", "submitted_value", "existing_value",
                     "verified_value", "selected_value", "current_decision", "decided_at",
                     "actor", "reason"])
    for c in conflicts.values():
        writer.writerow(neutralise_row([
            c["entity_id"], c["identifier_type"], c["submitted_value"],
            c["existing_value"], c["verified_value"], c["selected_value"],
            c["current_decision"], c["decided_at"], c["actor"], c["reason"]]))

    body = buf.getvalue()
    manifest = _CsvExportManifest(route="identifier-conflicts.csv", intake_id=intake.id,
                                  registered_row_count=row_count, events=len(events))
    manifest.emit(body)
    manifest.streamed_rows = len(conflicts)
    manifest.log()
    return Response(
        content=body, media_type="text/csv; charset=utf-8",
        headers=manifest.headers(f"identifier-conflicts-{intake.id}.csv"))


@router.get("/deliveries/{intake_id}/review-records.csv",
            summary="Every review record tied to this delivery, with its classification rule and version, as CSV")
async def review_records_csv_route(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    """The client-report's Analyst actions section (section 8) caps its
    review-records table at `_REVIEW_RECORD_ROW_CAP` (first 100, unresolved/
    not-yet-QA-approved first) — this route is the full export, including
    every record's classification rule and rule-set version (the permanent
    provenance a determination was made under, never altered by a later
    rule-set upgrade). Reaches review records via EITHER `source_record_id`
    (the manual single-entity review path) OR the delivery's own promoted
    `entity_id`s (the bulk `arc_pipeline.verify_and_classify` path this report
    exists for) — same linkage as `_analyst()` in the report's data layer."""
    from app.tefca_registry import models as reg
    from app.tefca_registry.rce import models as m

    intake = await _intake_or_404(db, intake_id)
    record_ids = select(m.RceSourceRecord.id).where(
        m.RceSourceRecord.source_intake_id == intake.id)
    entity_ids = select(m.RceCuratedRecord.canonical_entity_id).where(
        m.RceCuratedRecord.source_intake_id == intake.id,
        m.RceCuratedRecord.canonical_entity_id.isnot(None))
    predicate = or_(reg.ReviewRecord.source_record_id.in_(record_ids),
                    reg.ReviewRecord.entity_id.in_(entity_ids))
    # Count and rows in ONE consistent snapshot, over the identical predicate
    # (2026-10-03).
    conn, snap = await _open_consistent_snapshot()
    try:
        row_count = int((await snap.execute(
            select(func.count()).select_from(reg.ReviewRecord).where(predicate))).scalar() or 0)
        reviews = (await snap.execute(
            select(reg.ReviewRecord).where(predicate)
            # The CSV has no snapshot column.
            .options(defer(reg.ReviewRecord.verification_results, raiseload=True))
            .order_by(reg.ReviewRecord.created_at))).scalars().all()
    finally:
        await _close_consistent_snapshot(conn, snap)

    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["review_id", "entity_id", "source_record_id", "classification_bucket",
                     "classification_rule", "classification_rule_version",
                     "reviewer_resolution", "reclassified_to", "assigned",
                     "reviewed_at", "reportable_at", "created_at"])
    for r in reviews:
        writer.writerow(neutralise_row([
            r.review_id, str(r.entity_id) if r.entity_id else "",
            str(r.source_record_id) if r.source_record_id else "",
            r.classification_bucket, r.classification_rule, r.classification_rule_version,
            r.reviewer_resolution, r.reclassified_to,
            "yes" if r.assigned_to_user_id else "no",
            r.reviewed_at.isoformat() if r.reviewed_at else "",
            r.reportable_at.isoformat() if r.reportable_at else "",
            r.created_at.isoformat() if r.created_at else "",
        ]))

    body = buf.getvalue()
    manifest = _CsvExportManifest(route="review-records.csv", intake_id=intake.id,
                                  registered_row_count=row_count)
    manifest.emit(body)
    manifest.streamed_rows = len(reviews)
    manifest.log()
    return Response(
        content=body, media_type="text/csv; charset=utf-8",
        headers=manifest.headers(f"review-records-{intake.id}.csv"))


# ═══ exceptions ══════════════════════════════════════════════════════════════

@router.get("/deliveries/{intake_id}/exceptions",
            summary="The exception ledger for one delivery")
async def list_exceptions_route(
    intake_id: str,
    source_row: Optional[int] = Query(None, ge=1),
    entity_name: Optional[str] = Query(None, max_length=200),
    npi: Optional[str] = Query(None, max_length=40),
    rule_code: Optional[str] = Query(None, max_length=32),
    issue_type: Optional[str] = Query(None, max_length=64),
    severity: Optional[str] = Query(None, max_length=20),
    stage: Optional[str] = Query(None, description="QUALITY|PROMOTION|VERIFICATION"),
    status: Optional[str] = Query(None, description="issue resolution, e.g. OPEN"),
    from_: Optional[str] = Query(None, alias="from", description="created_at >= ISO"),
    to: Optional[str] = Query(None, description="created_at <= ISO"),
    assigned_to: Optional[str] = Query(None, description="holder user id"),
    disposition: Optional[str] = Query(None, description="current disposition"),
    all_runs: bool = Query(False),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    from app.tefca_registry.rce.exception_ledger import list_exceptions

    intake = await _intake_or_404(db, intake_id)
    try:
        result = await list_exceptions(
            db, intake.id, source_row=source_row, entity_name=entity_name, npi=npi,
            rule_code=rule_code, issue_type=issue_type, severity=severity, stage=stage,
            status=status, from_=from_, to=to, assigned_to=assigned_to,
            disposition=disposition, all_runs=all_runs, limit=limit, offset=offset)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    # Delivery processing that follows a decision (2026-11-18): each row says
    # what state its own processing is in, and the page says whether the
    # delivery's reconciliation is current. Read-only; absent table = nothing.
    from app.tefca_registry.rce import disposition_followups as followups
    items = result.get("items") if isinstance(result, dict) else None
    if isinstance(items, list):
        by_issue = await followups.latest_by_issue(
            db, [_as_uuid(row.get("issue_id")) for row in items])
        for row in items:
            row["processing"] = by_issue.get(str(row.get("issue_id")))
    result["disposition_processing"] = {
        **(await followups.summary(db, intake.id)),
        # Lets the page word its in-request notice for the mode in force.
        "deferred_enabled": await followups.active(db),
    }
    result["correlation"] = {"request_id": request_context.get("request_id")}
    return result


# ═══ verification coverage ═══════════════════════════════════════════════════

@router.get("/deliveries/{intake_id}/verification-coverage",
            summary="Per-source verification coverage of one delivery")
async def verification_coverage_route(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    """Viewer: counts of entities per source and outcome, never a value.

    `automated_coverage` is the whole-population figure (every eligible entity,
    every source) — the ONLY thing `sources.*` below already counted, restated
    as one eligible/covered/remaining triple so a screen does not have to sum
    four cards to answer "is this delivery done". `analyst_sample` is the
    SEPARATE, methodologically-approved statistical sample (see
    `qhin_sampling.CochranSampler`); it is deliberately not merged into
    `automated_coverage` — conflating "the whole population has been looked
    up" with "the audit sample is complete" is exactly the ambiguity this
    response exists to remove.
    """
    from app.tefca_registry.rce import delivery_jobs as jobs
    from app.tefca_registry.rce import verification_coverage as vc
    from app.tefca_registry.rce import automated_verification as av

    intake = await _intake_or_404(db, intake_id)
    job = await jobs.job_for_intake(db, intake.id)
    result = await vc.coverage_for_intake(db, intake.id, job=job)
    # Additive: why the denominator is smaller than the file (2026-10-13).
    received = int(intake.record_count or 0)
    result["population"] = {
        "records_received": received,
        "eligible": result.get("eligible"),
        "received_minus_eligible": max(0, received - int(result.get("eligible") or 0)),
        "explanation": ("Eligible = distinct promoted entities. Records that were held, rejected, "
                        "missing a key or excluded are not promoted, so they are outside "
                        "every source's denominator; they are neither attempted nor "
                        "'not attempted'. Records that merge into an entity already counted "
                        "also make the two numbers differ. See the Records tab "
                        "(disposition HELD) for held records."),
    }
    result["automated_coverage"] = await av.coverage_progress(db, intake.id)
    result["automated_coverage"]["automatic_scheduling_enabled"] = av.automated_coverage_enabled()
    result["analyst_sample"] = await _analyst_sample_summary(db, intake.id)
    return result


#: `verification-coverage` above is viewer-floor COUNTS only (Decision 1 of
#: the pre-merge review: content that returns delivered values needs
#: `reviewer`). These two routes return the entities themselves (name, NPI)
#: behind one coverage card's count, so they share the evidence floor the
#: disposition/exception routes above use, not the coverage route's.


def _verification_drilldown_http(exc) -> HTTPException:
    from app.reports.data.verification_drilldown import (UnknownSourceOrOutcome,
                                                          UnprovenOutcomeRefused)

    if isinstance(exc, UnprovenOutcomeRefused):
        return HTTPException(409, detail={"error": str(exc), "code": "OUTCOME_RECONCILIATION_PENDING"})
    if isinstance(exc, UnknownSourceOrOutcome):
        return HTTPException(422, str(exc))
    raise exc  # noqa: TRY004 -- programmer error, not a request error


@router.get("/deliveries/{intake_id}/verification-coverage/{source}/{outcome}",
            summary="Entities behind one coverage card's total (never 'failed')")
async def verification_coverage_entities_route(
    intake_id: str,
    source: str,
    outcome: str,
    sort: str = Query("line_number", description="line_number|entity_name|npi"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    """The paginated entity list behind one (source, outcome) total on the
    Verification tab — e.g. this delivery's NPPES "Not found" count. `source`
    is one of verification_coverage.SOURCES; `outcome` is one of
    verification_coverage.OUTCOMES, except `failed`, which this route refuses
    with 409 OUTCOME_RECONCILIATION_PENDING -- see
    verification_drilldown.UnprovenOutcomeRefused's own docstring.

    Never routes to the global synthetic Findings page or any cross-delivery
    listing — every row here is scoped to THIS intake_id, same as every other
    `/deliveries/{intake_id}/...` route in this file.
    """
    from app.reports.data.verification_drilldown import (UnknownSourceOrOutcome,
                                                          UnprovenOutcomeRefused,
                                                          list_outcome_entities)

    intake = await _intake_or_404(db, intake_id)
    if outcome == "not_attempted":
        # Not an evidence outcome: the promoted entities with NO row for the source.
        from app.tefca_registry.rce import verification_coverage as _vc
        try:
            result = await _vc.list_not_attempted(db, intake.id, source, limit=limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        result["correlation"] = {"request_id": request_context.get("request_id")}
        return result
    try:
        result = await list_outcome_entities(
            db, intake.id, source=source, outcome=outcome,
            limit=limit, offset=offset, sort=sort)
    except (UnprovenOutcomeRefused, UnknownSourceOrOutcome) as exc:
        raise _verification_drilldown_http(exc)
    result["correlation"] = {"request_id": request_context.get("request_id")}
    return result


@router.get("/deliveries/{intake_id}/verification-coverage/{source}/{outcome}/csv",
            summary="The same entity list as a controlled CSV export")
async def verification_coverage_entities_csv_route(
    intake_id: str,
    source: str,
    outcome: str,
    sort: str = Query("line_number"),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    from app.reports.data.verification_drilldown import (UnknownSourceOrOutcome,
                                                          UnprovenOutcomeRefused,
                                                          count_outcome_entities,
                                                          iter_outcome_entities_csv_rows,
                                                          validate_source_outcome)

    intake = await _intake_or_404(db, intake_id)
    try:
        validate_source_outcome(source, outcome)
    except (UnprovenOutcomeRefused, UnknownSourceOrOutcome) as exc:
        raise _verification_drilldown_http(exc)

    # Consistent snapshot between the COUNT and the stream (2026-10-03):
    # a DEDICATED connection, separate from the shared per-request `db`
    # session. Postgres requires `SET TRANSACTION ISOLATION LEVEL` to be a
    # transaction's first statement -- the shared session's first statement
    # is already spent by the time this route body runs (the `require_role`
    # auth dependency queries the user row first, and FastAPI resolves
    # dependencies before the route function). A fresh connection sidesteps
    # that entirely: its first statement genuinely is this one, so the row
    # count registered up front and the rows later streamed are guaranteed
    # to be read against the IDENTICAL database snapshot, not merely
    # "probably fine because the tables are append-only".
    from app.core.database import engine

    conn = await engine.connect()
    await conn.execution_options(isolation_level="REPEATABLE READ")
    await conn.execute(text("SET TRANSACTION READ ONLY"))
    try:
        row_count = await count_outcome_entities(conn, intake.id, source=source, outcome=outcome)
    except (UnprovenOutcomeRefused, UnknownSourceOrOutcome) as exc:
        await conn.close()
        raise _verification_drilldown_http(exc)

    import csv
    import hashlib
    import io

    from fastapi.responses import StreamingResponse

    export_id = str(uuid.uuid4())

    async def _rows():
        buf = io.StringIO()
        writer = csv.writer(buf)
        digest = hashlib.sha256()
        byte_count = 0
        streamed_rows = 0

        def _emit(text_chunk: str) -> str:
            nonlocal byte_count
            encoded = text_chunk.encode("utf-8")
            digest.update(encoded)
            byte_count += len(encoded)
            return text_chunk

        try:
            writer.writerow(["entity_id", "source_record_id", "line_number", "entity_name",
                             "npi", "source_record_count"])
            yield _emit(buf.getvalue())
            async for r in iter_outcome_entities_csv_rows(
                    conn, intake.id, source=source, outcome=outcome, sort=sort):
                buf.seek(0)
                buf.truncate(0)
                writer.writerow(neutralise_row([r.entity_id, r.source_record_id, r.line_number,
                                 r.entity_name, r.npi, r.source_record_count]))
                streamed_rows += 1
                yield _emit(buf.getvalue())
        finally:
            # The dedicated connection's read-only transaction is only ever
            # committed/rolled back here, after the SAME snapshot has served
            # both the count above and every row below -- never reused for
            # anything else, never left open past this one export.
            await conn.rollback()
            await conn.close()

        # Registered manifest (2026-10-03): the logical row count this SAME
        # consistent-snapshot transaction counted up front, the exact byte
        # count and SHA-256 of what was actually streamed (computed
        # incrementally, never buffering the whole export in memory to get
        # them), and the row-count-mismatch check that would catch a
        # snapshot inconsistency directly rather than assuming one can't
        # happen. Checkable by `export_id` in the structured log, same
        # pattern this app already uses for request-level audit facts.
        logger.info(
            "csv_export_manifest",
            extra={"export_id": export_id, "intake_id": str(intake.id),
                  "source": source, "outcome": outcome, "sort": sort,
                  "registered_row_count": row_count, "streamed_row_count": streamed_rows,
                  "row_count_reconciles": row_count == streamed_rows,
                  "byte_count": byte_count, "sha256": digest.hexdigest()})

    from app.reports.routes import download_headers
    return StreamingResponse(
        _rows(), media_type="text/csv; charset=utf-8",
        headers=download_headers(f"verification-{source}-{outcome}-{intake.id}.csv",
                                 extra={"X-Returned-Rows": str(row_count),
                                       "X-Export-Id": export_id}))


# ═══ SAM public-extract supplementary screen (distinct source) ═══════════════
#
# The extract screen's own enumeration: `verification_coverage`'s generic
# outcome vocabulary would label a candidate "not_found" (REVIEW → not_found
# by that module's documented mapping), so the extract gets its OWN routes
# with its own truthful words instead of being wedged into the drilldown.
# Counts are viewer-floor (same as /verification-coverage); the candidate
# list returns names/NPIs and therefore shares the evidence floor.


@router.get("/deliveries/{intake_id}/sam-extract",
            summary="SAM public-extract supplementary screen: exact per-entity outcomes")
async def sam_extract_summary_route(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    """Viewer: one authoritative CURRENT outcome per eligible entity (latest
    extract row), historical/duplicate rows counted separately, exact
    candidate / no-candidate / unavailable / missing counts reconciled to the
    eligible population, and the extract edition(s) consulted. A candidate is
    never a confirmed exclusion; a no-candidate is never exclusion clearance;
    the SAM primary API's availability is reported under 'sam', untouched."""
    from app.tefca_registry.rce import sam_extract_enumeration as se

    intake = await _intake_or_404(db, intake_id)
    result = await se.extract_summary(db, intake.id)
    # The edition IN MEMORY now (full sha256), so an operator can pin exactly that edition for
    # `scope=sam_extract_edition` and RCE_SAM_EXTRACT_PINNED_SHA256. Read-only: it never loads or refreshes the
    # extract; null fields mean nothing is loaded in this process yet (a screen or an edition-run attempt loads it).
    from app.Tefca import sam_extract as _extract
    result["loaded_edition"] = _extract.loaded_edition()
    result["correlation"] = {"request_id": request_context.get("request_id")}
    return result


@router.get("/deliveries/{intake_id}/sam-extract/candidates",
            summary="The extract CANDIDATE entities (analyst worklist input), paginated")
async def sam_extract_candidates_route(
    intake_id: str,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    """Reviewer (evidence floor — returns entity names/NPIs): one row per
    candidate ENTITY with its latest evidence row id, edition provenance
    (publication date, extract sha256, match methods), duplicate-generation
    count, and the EXC-001 ledger finding when one exists (`null` marks a
    candidate written before EXC-001 existed — the backfill's target set).
    Candidates are potential matches awaiting analyst determination, never
    confirmed exclusions; nothing here adjudicates."""
    from app.tefca_registry.rce import sam_extract_enumeration as se

    intake = await _intake_or_404(db, intake_id)
    result = await se.list_candidates(db, intake.id, limit=limit, offset=offset)
    result["correlation"] = {"request_id": request_context.get("request_id")}
    return result


@router.post("/deliveries/{intake_id}/sam-extract/candidates/backfill-issues",
             summary="Place pre-EXC-001 extract candidates on the analyst worklist "
                     "(dry-run by default)")
async def sam_extract_backfill_route(
    intake_id: str,
    request: Request,
    dry_run: bool = Query(True, description=(
        "True (default): report exactly what a write would do — the approval "
        "artifact — and write nothing. False: write one OPEN EXC-001 finding "
        "per candidate not already carrying an undecided one.")),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("program_manager")),
):
    """PROGRAM MANAGER — an explicit, human-authorized act, same bar as the
    coverage run endpoint. Idempotent: the writer returns an already-open
    undecided finding instead of duplicating it, so re-running (or running
    after the live screen path already wrote some) changes nothing it already
    did. Writes ONLY `rce_issues` rows; never evidence, dispositions, buckets,
    entity status or adjudications. The write itself is audited."""
    from app.tefca_registry.rce import sam_extract_enumeration as se

    intake = await _intake_or_404(db, intake_id)
    actor = getattr(user, "email", None) or "SYSTEM"
    result = await se.backfill_candidate_issues(db, intake.id, dry_run=dry_run,
                                                actor=actor)
    if not dry_run:
        await _audit(db, "sam_extract_candidate_backfill", user, request, {
            "intake_id": str(intake.id),
            "candidates": result["candidates"],
            "written": result["written"],
            "already_on_worklist": result["already_on_worklist"],
            "identity_refused": result.get("identity_refused", 0),
            "correlation_id": request_context.correlation_id(),
        })
    result["correlation"] = {"request_id": request_context.get("request_id")}
    return result


async def _analyst_sample_summary(db, intake_id) -> Dict[str, Any]:
    """Calculated vs. actual analyst-review sample size for one delivery,
    read-only (never draws or persists a plan). Distinct from
    `automated_coverage` above: this is Cochran's formula over the delivery's
    eligible population, and the ACTUAL figure is only nonzero once a Program
    Manager has actually created a review cycle for this delivery."""
    from app.tefca_registry.rce.reconciliation import reconcile_delivery
    from app.tefca_registry.rce.verification_coverage import _eligible_count
    from app.tefca_registry.sampling_engine import CochranSampler
    from app.tefca_registry import review_cycle as rc

    eligible = await _eligible_count(db, intake_id)
    calculated = CochranSampler().calculate_sample_size(eligible) if eligible else 0

    cycles = await rc.read_review_cycle(db, intake_id)
    plans = cycles.get("plans") or []
    latest = plans[0] if plans else None
    actual_sample_size = latest.get("sample_size") if latest else 0
    linked = (latest.get("membership_count", 0) - latest.get("unlinked_members", 0)) if latest else 0

    recon = None
    try:
        recon = await reconcile_delivery(db, intake_id)
    except Exception:  # noqa: BLE001 - this summary must not fail the coverage read
        recon = None

    return {
        "eligible_population": eligible,
        "calculated_sample_size": calculated,
        "review_cycle_exists": latest is not None,
        # The id a delivery-scoped report request must name in
        # parameters.review_cycle_id (see generator.py's job_id/intake_id
        # cross-check). None until a Program Manager creates the cycle, and
        # None (not a fabricated id) if a legacy sample predates this fix and
        # was never linked to a ReviewCycle row - see read_review_cycle.
        "review_cycle_id": latest.get("review_cycle_id") if latest else None,
        "actual_sample_size": actual_sample_size,
        "actual_sample_verified": linked,
        "reconciliation_passed": bool(recon.get("passed")) if recon else None,
        "note": ("Calculated from Cochran's formula (95% confidence, 5% margin, "
                 "finite-population correction) over this delivery's eligible "
                 "population. The sample is smaller than the population by "
                 "design when the approved methodology says so; that is not a "
                 "processing gap."),
    }


@router.post("/deliveries/{intake_id}/verification-coverage/run",
             summary="Run one batch of automated verification coverage over eligible entities")
async def run_verification_coverage(
    intake_id: str,
    request: Request,
    batch_size: int = Query(100, ge=1, le=500),
    scope: str = Query("full", pattern="^(full|sam_extract|sam_extract_edition)$", description=(
        "full: all-source first lookup for entities with no evidence at all. "
        "sam_extract: append ONLY the SAM public-extract supplementary row to "
        "entities that have evidence but no SAM_EXTRACT_SUPPLEMENTARY row — "
        "no other source is re-asked, no quota re-spent. "
        "sam_extract_edition: append ONLY the extract row, for every eligible entity that has no row for the "
        "PINNED edition (`edition_sha256`); older editions' rows are kept untouched.")),
    after_entity_id: Optional[uuid.UUID] = Query(None, description=(
        "Continue after this entity id: the `next_after_entity_id` of a "
        "response whose `identity_refusal_scan_limit_reached` is true. Omit "
        "otherwise.")),
    edition_sha256: Optional[str] = Query(None, pattern="^[0-9a-f]{64}$", description=(
        "sam_extract_edition only (required there): SHA-256 of the extract edition this run is pinned to - "
        "the loaded edition's `extract_sha256` (GET .../sam-extract or the extract readiness). Refused (409) "
        "when the loaded edition is a different one.")),
    name_only_submitted: bool = Query(False, description=(
        "sam_extract_edition only. For a record identity validation refused whose delivered record submitted NO "
        "NPI (the classifier's definition: the delivered value, stripped, is empty) in a delivery assessed on or "
        "after the blank-NPI effective date: screen that record's submitted name only (no NPI sent), keep every "
        "other identity check, and record the result RECORD-SCOPED (rce_record_sam_screenings, "
        "screen_basis=SUBMITTED_VALUES_NAME_ONLY, identity_confirmed=false). Nothing is written to the entity "
        "evidence store, so the entity is not counted as covered. Any other refusal stands. Every call is "
        "audited.")),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("program_manager")),
):
    """PROGRAM MANAGER — an explicit, human-authorized batch, regardless of
    whether unattended scheduling (`ENABLE_AUTOMATED_VERIFICATION_COVERAGE`)
    is on. Never creates a ReviewRecord or a review cycle; see
    `automated_verification.py` for why that separation is deliberate. Call
    again (or let the scheduler, if enabled) until the response's `remaining`
    is 0 or `no_further_lookups_possible` is true. Batches for one delivery
    are serialized; a concurrent call returns `skipped_lock: true` and
    processes nothing.

    A record refused at identity validation is not looked up and nothing is
    persisted for it; it is reported in `outcomes` (`IDENTITY_REFUSED`, with
    the reason) and counted in `identity_refused`, and stays in `remaining`.
    A call that refused anything writes one audit row (the act and the
    refused entity ids with their reasons, never delivered data), so the
    refusals outlive the response."""
    from app.tefca_registry.rce import automated_verification as av

    intake = await _intake_or_404(db, intake_id)
    if scope == av.SCOPE_SAM_EXTRACT_EDITION and not edition_sha256:
        raise HTTPException(status_code=422, detail="scope=sam_extract_edition requires edition_sha256")
    if scope != av.SCOPE_SAM_EXTRACT_EDITION and edition_sha256:
        raise HTTPException(status_code=422, detail="edition_sha256 applies only to scope=sam_extract_edition")
    if name_only_submitted and scope != av.SCOPE_SAM_EXTRACT_EDITION:
        raise HTTPException(status_code=422, detail="name_only_submitted applies only to scope=sam_extract_edition")
    try:
        result = await av.run_coverage_batch(
            db, intake.id, batch_size=batch_size, scope=scope,
            actor=getattr(user, "email", None) or "SYSTEM",
            after_entity_id=after_entity_id, edition_sha256=edition_sha256,
            name_only_submitted=name_only_submitted)
    except (av.SamExtractScreeningDisabled, av.SamExtractEditionRefused, av.NameOnlyStoreNotApplied) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if result.get("identity_refused"):
        await _audit(db, "verification_coverage_identity_refused", user, request,
                     coverage_refusal_audit_metadata(intake.id, result))
    if name_only_submitted:
        # EVERY name-only call is audited (owner, 2026-11-27), including one that screened nothing: it is a
        # deliberate change of screening basis. Ids and counts only - never a submitted name.
        await _audit(db, "verification_coverage_name_only_screening", user, request,
                     name_only_audit_metadata(intake.id, result, edition_sha256))
    return result


#: Screened records named in one name-only audit row; the counts are always exact.
NAME_ONLY_AUDIT_CAP = 500


def name_only_audit_metadata(intake_id, result: Dict[str, Any], edition_sha256: Optional[str]) -> Dict[str, Any]:
    """What a name-only screening call leaves in the audit trail: the basis, the edition, exact counts by outcome,
    and the delivered records screened (ids and outcome only; capped). No delivered value is included."""
    from app.tefca_registry.rce import automated_verification as av

    screened = [o for o in result.get("outcomes") or [] if o.get("outcome") == av.OUTCOME_NAME_ONLY_RECORDED]
    return {
        "intake_id": str(intake_id), "scope": result.get("scope"),
        "screen_basis": av.SCREEN_BASIS_NAME_ONLY_SUBMITTED, "identity_confirmed": False,
        "edition_sha256": edition_sha256,
        "name_only_screened": len(screened),
        "name_only_by_outcome": result.get("name_only_by_outcome") or {},
        "name_only_recorded_for_edition": result.get("name_only_recorded_for_edition") or {},
        "identity_refused": result.get("identity_refused"),
        "retry_pending": (result.get("by_outcome") or {}).get(av.OUTCOME_RETRY_PENDING, 0),
        "screened_records": [{"source_record_id": o.get("source_record_id"), "outcome": o.get("name_only_outcome")}
                             for o in screened[:NAME_ONLY_AUDIT_CAP]],
        "screened_records_truncated": len(screened) > NAME_ONLY_AUDIT_CAP,
        "entity_evidence_written_for_name_only": False,
        "correlation_id": request_context.correlation_id(),
    }


#: Refused entities named in one coverage audit row; the count is always exact.
COVERAGE_REFUSAL_AUDIT_CAP = 200


def coverage_refusal_audit_metadata(intake_id, result: Dict[str, Any]) -> Dict[str, Any]:
    """What a coverage call that refused records leaves in the audit trail:
    the counts, and the refused entity ids with the reason each was refused
    (capped). No delivered value is included."""
    from app.tefca_registry.rce import automated_verification as av

    refused = [o for o in result.get("outcomes") or []
               if o.get("outcome") == av.OUTCOME_IDENTITY_REFUSED]
    return {
        "intake_id": str(intake_id), "scope": result.get("scope"),
        "identity_refused": result.get("identity_refused"),
        "looked_up": result.get("processed_this_call"),
        "remaining": result.get("remaining"),
        "refused_entities": [{"entity_id": o.get("entity_id"), "reason": o.get("reason")}
                             for o in refused[:COVERAGE_REFUSAL_AUDIT_CAP]],
        "refused_entities_truncated": len(refused) > COVERAGE_REFUSAL_AUDIT_CAP,
        "persisted_for_refused": False,
        "correlation_id": request_context.correlation_id(),
    }


# ═══ audit ═══════════════════════════════════════════════════════════════════

@router.get("/deliveries/{intake_id}/audit",
            summary="Every audited act about one delivery, newest first")
async def delivery_audit_route(
    intake_id: str,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    job_id: Optional[str] = Query(None, description=(
        "The delivery job the client is showing. Echoed as requested_job_id "
        "beside the intake's latest job so the header never silently swaps jobs.")),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    """A union of six evidence sources, each bounded, sorted by time.

    Registry audit rows whose metadata names the intake or the job; platform
    audit rows keyed to either id (or correlated to the job); stage events;
    disposition events; identifier decision events; report links.
    """
    from app.models.database import AuditLog
    from app.tefca_registry import models as reg
    from app.tefca_registry.rce import delivery_jobs as jobs
    from app.tefca_registry.rce import stage_events

    from app.tefca_registry.identity import actor_facts, resolve_principals

    intake = await _intake_or_404(db, intake_id)
    job = await jobs.job_for_intake(db, intake.id)
    ids = [str(intake.id)] + ([str(job.id)] if job else [])
    if job_id and job_id not in ids:
        ids.append(job_id)
    entries: List[Dict[str, Any]] = []
    truncated: Dict[str, bool] = {}

    # Every entry carries the governed facts as FIRST-CLASS fields (QA-023..
    # QA-028): a UTC timestamp with offset, event type, resource type/id, the
    # correlation id, the actor CLASS (human / service / system) beside the
    # actor, and a display label. `detail` keeps the raw payload.
    def add(source, at, action, actor, ref, detail, *, event_type=None,
            resource_type=None, resource_id=None, correlation_id=None,
            actor_class=None, executing_service=None, human_initiator=None):
        facts = (actor_facts(service=executing_service, actor_email=human_initiator)
                 if executing_service else actor_facts(actor_email=actor))
        if actor_class:
            facts["actor_class"] = actor_class
        entries.append({"at": _iso(at), "_key": _utc_naive(at), "source": source,
                        "action": action, "label": _audit_label(action),
                        "event_type": event_type or _event_type_of(source, action),
                        "resource_type": resource_type or _resource_type_of(source),
                        "resource_id": resource_id or ref,
                        "correlation_id": correlation_id,
                        "actor": actor, "ref": ref, "detail": detail, **facts})

    registry_rows = (await db.execute(
        select(reg.TefcaRegAuditLog).where(or_(*[
            cast(reg.TefcaRegAuditLog.metadata_, Text).ilike(f"%{i}%") for i in ids]))
        .order_by(reg.TefcaRegAuditLog.created_at.desc()).limit(AUDIT_SOURCE_CAP)
    )).scalars().all()
    truncated["tefca_reg_audit_log"] = len(registry_rows) >= AUDIT_SOURCE_CAP
    for row in registry_rows:
        meta = row.metadata_ or {}
        add("tefca_reg_audit_log", row.created_at, row.action, row.actor_email,
            str(row.id), {"entity_id": str(row.entity_id) if row.entity_id else None,
                          "metadata": meta},
            resource_type="entity" if row.entity_id else "registry",
            resource_id=str(row.entity_id) if row.entity_id else str(row.id),
            correlation_id=meta.get("correlation_id") or meta.get("request_id"),
            actor_class="human" if row.actor_email and "@" in str(row.actor_email) else "system")

    platform_rows = (await db.execute(
        select(AuditLog).where(or_(AuditLog.resource_id.in_(ids),
                                   AuditLog.correlation_id.in_(ids)))
        .order_by(AuditLog.created_at.desc()).limit(AUDIT_SOURCE_CAP))).scalars().all()
    truncated["audit_logs"] = len(platform_rows) >= AUDIT_SOURCE_CAP
    principals = await resolve_principals(db, [r.user_id for r in platform_rows if r.user_id])
    for row in platform_rows:
        who = principals.get(str(row.user_id)) if row.user_id else None
        add("audit_logs", row.created_at, row.action,
            (who or {}).get("label") or (str(row.user_id) if row.user_id else None), str(row.id),
            {"event_type": row.event_type, "outcome": row.outcome,
             "resource_type": row.resource_type, "resource_id": row.resource_id,
             "correlation_id": row.correlation_id, "details": row.details,
             "actor_user_id": str(row.user_id) if row.user_id else None},
            event_type=row.event_type, resource_type=row.resource_type,
            resource_id=row.resource_id, correlation_id=row.correlation_id,
            actor_class="human" if row.user_id else "system")

    if job is not None:
        for ev in await stage_events.timeline(db, job.id):
            add("rce_delivery_stage_events", ev["completed_at"] or ev["started_at"],
                f"{ev['stage']}:{ev['status']}", ev["worker_id"], ev["id"], ev,
                event_type="delivery_stage", resource_type="delivery_job",
                resource_id=str(job.id),
                correlation_id=ev.get("correlation_id") or str(job.id),
                executing_service=ev["worker_id"],
                human_initiator=(ev.get("detail") or {}).get("actor") if isinstance(ev.get("detail"), dict) else None)

    disp_rows = (await db.execute(
        select(tm.RceDispositionEvent).where(tm.RceDispositionEvent.intake_id == intake.id)
        .order_by(tm.RceDispositionEvent.decided_at.desc()).limit(AUDIT_SOURCE_CAP)
    )).scalars().all()
    truncated["rce_disposition_events"] = len(disp_rows) >= AUDIT_SOURCE_CAP
    for row in disp_rows:
        payload = row.to_dict()
        add("rce_disposition_events", row.decided_at,
            f"disposition:{row.disposition}", row.actor, str(row.id), payload,
            event_type="disposition", resource_type="curated_record",
            resource_id=payload.get("curated_record_id") or payload.get("source_record_id"),
            correlation_id=payload.get("correlation_id") or payload.get("request_id"),
            actor_class="human" if row.actor and "@" in str(row.actor) else "service")

    ident_rows = (await db.execute(
        select(tm.TefcaIdentifierDecisionEvent)
        .where(tm.TefcaIdentifierDecisionEvent.intake_id == intake.id)
        .order_by(tm.TefcaIdentifierDecisionEvent.decided_at.desc()).limit(AUDIT_SOURCE_CAP)
    )).scalars().all()
    truncated["tefca_identifier_decision_events"] = len(ident_rows) >= AUDIT_SOURCE_CAP
    for row in ident_rows:
        payload = row.to_dict()
        add("tefca_identifier_decision_events", row.decided_at,
            f"identifier:{row.decision}", row.actor, str(row.id), payload,
            event_type="identifier_decision", resource_type="entity",
            resource_id=payload.get("entity_id"),
            correlation_id=payload.get("correlation_id") or payload.get("request_id"),
            actor_class="human" if row.actor and "@" in str(row.actor) else "service")

    for row in (await db.execute(
            select(tm.RceDeliveryReportLink)
            .where(tm.RceDeliveryReportLink.intake_id == intake.id))).scalars().all():
        add("rce_delivery_report_links", row.generated_at,
            f"report:{row.report_type}", row.generated_by, str(row.id), row.to_dict(),
            event_type="reporting", resource_type="report", resource_id=row.report_id,
            correlation_id=row.correlation_id,
            actor_class="human" if row.generated_by and "@" in str(row.generated_by) else "system")

    entries.sort(key=lambda e: e["_key"], reverse=True)
    total = len(entries)
    page = entries[offset:offset + limit]
    for e in page:
        e.pop("_key", None)
    return {"intake_id": str(intake.id), "job_id": str(job.id) if job else None,
            # Labelled identifiers (QA-029): the job the client asked about and
            # the intake's latest job are two facts, not one.
            "identifiers": {"intake_id": str(intake.id),
                            "latest_job_id": str(job.id) if job else None,
                            "requested_job_id": job_id,
                            "request_id": request_context.get("request_id")},
            "items": page, "count": len(page), "total": total, "offset": offset,
            "limit": limit, "source_caps": {"per_source": AUDIT_SOURCE_CAP,
                                            "truncated": truncated},
            "correlation": {"request_id": request_context.get("request_id")}}


_EVENT_TYPE_BY_SOURCE = {
    "tefca_reg_audit_log": "registry", "audit_logs": "platform",
    "rce_delivery_stage_events": "delivery_stage", "rce_disposition_events": "disposition",
    "tefca_identifier_decision_events": "identifier_decision",
    "rce_delivery_report_links": "reporting",
}
_RESOURCE_TYPE_BY_SOURCE = {
    "tefca_reg_audit_log": "registry", "audit_logs": "platform",
    "rce_delivery_stage_events": "delivery_job", "rce_disposition_events": "curated_record",
    "tefca_identifier_decision_events": "entity", "rce_delivery_report_links": "report",
}


def _event_type_of(source: str, action: str) -> str:
    return _EVENT_TYPE_BY_SOURCE.get(source, source)


def _resource_type_of(source: str) -> str:
    return _RESOURCE_TYPE_BY_SOURCE.get(source, source)


def _audit_label(action: Optional[str]) -> str:
    """One display label for the two naming styles (QA-028): `STAGE:STATUS`
    from the delivery pipeline and `snake_case` from the registry."""
    if not action:
        return "Event"
    text_ = str(action)
    if ":" in text_:
        left, right = text_.split(":", 1)
        return f"{left.replace('_', ' ').title()} {right.replace('_', ' ').lower()}"
    return text_.replace("_", " ").capitalize()


# ═══ analyst dispositions on issues ══════════════════════════════════════════

#: API vocabulary for analyst dispositions (UPPER_SNAKE, as the frontend sends
#: it). Each maps onto lane P's curation.DISPOSITION_DECISIONS by lower-casing.
ISSUE_DECISIONS = ("ACCEPT", "REJECT", "CORRECT", "CONFIRM_EXISTING", "CONFIRM_SUBMITTED",
                   "REQUEST_EVIDENCE", "DEFER", "ESCALATE")
#: Fallback mapping onto the Issue Ledger state machine when lane P's
#: apply_disposition is absent.
_FALLBACK_TRANSITION = {
    "ACCEPT": "APPROVED", "REJECT": "REJECTED", "CORRECT": "APPROVED",
    "CONFIRM_EXISTING": "REJECTED", "CONFIRM_SUBMITTED": "APPROVED",
    "REQUEST_EVIDENCE": "UNDER_REVIEW", "DEFER": "UNDER_REVIEW", "ESCALATE": "UNDER_REVIEW",
}


class IssueDispositionBody(BaseModel):
    decision: str = Field(..., min_length=1, max_length=32,
                          description="|".join(ISSUE_DECISIONS))
    reason: str = Field(..., min_length=1, max_length=4000,
                        description="Why. Required; an unexplained decision is refused.")
    corrected_value: Optional[str] = Field(None, max_length=2000)


#: DEF-005 §7 — the operator-facing refusal when a disposition for the SAME
#: finding is already running. Fixed wording: it reaches the screen as-is.
DISPOSITION_IN_FLIGHT_MESSAGE = (
    "A disposition for this finding is already being processed. Wait for it "
    "to complete, then refresh the decision history before deciding again.")
#: The machine code a client matches on; the envelope's generic 409 code
#: (CONFLICT) also covers the terminal-finding and identifier refusals, which
#: is why this one is named (MQA-2026-011).
DISPOSITION_IN_FLIGHT_CODE = "DISPOSITION_IN_FLIGHT"


#: The delivery whose decision slot the guard should also take, or None.
_GUARD_DECISION_INTAKE: ContextVar[Optional[str]] = ContextVar(
    "disposition_guard_decision_intake", default=None)
#: The delivery whose promotion/reconciliation lock the guard should also take
#: in SHARED mode, for a SYNCHRONOUS save (2026-11-19), or None.
_GUARD_SYNC_INTAKE: ContextVar[Optional[str]] = ContextVar(
    "disposition_guard_sync_intake", default=None)


@asynccontextmanager
async def _issue_disposition_guard(issue_id, decision_intake_id=None):
    """One disposition chain per finding at a time (DEF-005 §7).

    A hold-releasing disposition re-promotes and reconciles the WHOLE delivery
    — 75.8 s observed on the 24,589-record September delivery (request id
    ffb44190-dae2-453c-a7b9-9b4b34dd5561) — and the chain commits in stages,
    so a duplicate submitted while the first is in flight could start a SECOND
    promotion/reconciliation over the same records. The terminal-finding 409
    only protects once the first chain's resolution has committed; this closes
    the window before that.

    The lock is a SESSION-level Postgres advisory lock held on a DEDICATED
    connection for the request's whole duration — transaction-scoped would
    release at the chain's first internal commit, and a lock on the request
    session's own connection would not survive the session's commit/refresh
    cycle predictably. If the process dies, the connection dies and Postgres
    releases the lock; if the unlock itself fails, the connection is
    INVALIDATED rather than returned to the pool still holding the lock.
    """
    from app.core.database import engine

    key = f"issue-disposition:{issue_id}"
    if decision_intake_id is None:
        decision_intake_id = _GUARD_DECISION_INTAKE.get()
    sync_intake_id = _GUARD_SYNC_INTAKE.get()
    conn = await engine.connect()
    acquired = False
    slot = False
    shared = False
    try:
        acquired = bool((await conn.execute(
            text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))"),
            {"k": key})).scalar())
        if not acquired:
            refusal = HTTPException(409, DISPOSITION_IN_FLIGHT_MESSAGE)
            refusal.code = DISPOSITION_IN_FLIGHT_CODE
            raise refusal
        if decision_intake_id is not None:
            # Deferred processing (2026-11-18): decisions for ONE delivery are
            # recorded one at a time, on this same dedicated connection (no
            # extra pooled connection per waiting request). Bounded wait, then
            # a refusal that has written nothing. It is not the worker's lock:
            # a decision never waits for promotion or reconciliation.
            from app.tefca_registry.rce import disposition_followups as followups

            slot = await followups.acquire_decision_slot(conn, decision_intake_id)
            if not slot:
                refusal = HTTPException(409, followups.DELIVERY_DECISION_BUSY_MESSAGE)
                refusal.code = followups.DELIVERY_DECISION_BUSY_CODE
                raise refusal
        if sync_intake_id is not None:
            # Synchronous save (2026-11-19): it promotes and reconciles the
            # whole delivery inside this request, so it holds the worker's
            # lock in SHARED mode until it ends, on this same connection.
            # Other synchronous saves share it (unchanged between them); the
            # worker cannot start under it. Outstanding work is counted AFTER
            # the lock is held: a FAILED row retried one moment later is
            # queued behind this save instead of running beside it.
            from app.tefca_registry.rce import disposition_followups as followups

            shared = await followups.acquire_synchronous_slot(conn, sync_intake_id)
            blocked = (
                (followups.PROCESSING_PENDING_CODE, followups.PROCESSING_PENDING_MESSAGE)
                if not shared else await followups.admission_refusal(conn, sync_intake_id))
            if blocked is not None:
                refusal = HTTPException(409, blocked[1])
                refusal.code = blocked[0]
                raise refusal
        yield
    finally:
        if shared:
            try:
                from app.tefca_registry.rce import disposition_followups as followups

                await followups.release_synchronous_slot(conn, sync_intake_id)
            except Exception:  # noqa: BLE001 - never return a still-locked conn
                await conn.invalidate()
                acquired = False
                slot = False
        if slot:
            try:
                from app.tefca_registry.rce import disposition_followups as followups

                await followups.release_decision_slot(conn, decision_intake_id)
            except Exception:  # noqa: BLE001 - never return a still-locked conn
                await conn.invalidate()
                acquired = False
        if acquired:
            try:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))"),
                    {"k": key})
            except Exception:  # noqa: BLE001 - never return a still-locked conn
                await conn.invalidate()
        await conn.close()


@router.post("/issues/{issue_id}/dispositions",
             summary="Record an analyst disposition on a finding")
async def post_issue_disposition(
    issue_id: str,
    body: IssueDispositionBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    from app.tefca_registry.rce import curation
    from app.tefca_registry.rce import models as m

    if not body.reason.strip():
        raise HTTPException(422, "A reason is required for every disposition.")
    decision = body.decision.strip().upper()
    if decision not in ISSUE_DECISIONS:
        raise HTTPException(422, f"decision must be one of {list(ISSUE_DECISIONS)}")
    issue_uuid = _as_uuid(issue_id)
    issue = await db.get(m.RceIssue, issue_uuid) if issue_uuid else None
    if issue is None:
        raise HTTPException(404, f"No issue {issue_id}")

    actor = getattr(user, "email", None) or "SYSTEM"
    actor_id = getattr(user, "id", None)
    # Captured now: a refusal rolls the session back, which expires the row,
    # and an audit written after that must not lazy-load it.
    issue_facts = {
        "issue_id": str(issue.id), "issue_code": issue.issue_code,
        "intake_id": str(issue.source_intake_id),
        "source_record_id": (str(issue.source_record_id)
                             if issue.source_record_id else None),
        "resolution": issue.resolution,
    }
    apply = getattr(curation, "apply_disposition", None)

    # Deferred delivery processing (2026-11-18). The idempotency lookup comes
    # BEFORE the guard and before anything is written: a repeated submission
    # (lost response, double click, browser retry) is answered from the stored
    # row and applies nothing a second time.
    from app.tefca_registry.rce import disposition_followup_models as fum
    from app.tefca_registry.rce import disposition_followups as followups

    deferred = apply is not None and await followups.active(db)
    blocked = None if deferred else await followups.admission_refusal(db, issue.source_intake_id)
    if blocked is not None:
        # Flag off while earlier decisions are still being processed (a
        # synchronous save would promote and reconcile the whole delivery at
        # the same time as the worker), or while one's processing FAILED and
        # awaits a retry (this save would promote that reviewer's released
        # record under this reviewer's name). Refused before anything is written.
        refusal = HTTPException(409, blocked[1])
        refusal.code = blocked[0]
        raise refusal
    pending_row = None
    if deferred:
        idem_key = followups.clean_key(request.headers.get("Idempotency-Key"))
        payload_fp = followups.fingerprint(decision, body.reason, body.corrected_value)
        earlier = await followups.find_by_key(db, issue.id, idem_key)
        if earlier is not None:
            if earlier.payload_fingerprint != payload_fp:
                raise HTTPException(422, IDEMPOTENCY_KEY_REUSED_MESSAGE)
            return _replayed_disposition_response(earlier)
        pending_row = followups.new_row(
            kind=fum.KIND_ISSUE_DISPOSITION, intake_id=issue.source_intake_id,
            issue_id=issue.id, source_record_id=issue.source_record_id,
            decision=decision, reason=body.reason.strip(), actor=actor,
            actor_id=actor_id, attribution=fum.ATTRIBUTION_HUMAN,
            idempotency_key=idem_key, payload_fingerprint=payload_fp)
    pending_id = pending_row.id if pending_row is not None else None

    async def _close_pending(state: str, code: str, exc: BaseException) -> None:
        """Every exit after a possible partial commit takes the row out of
        RECEIVED, on a fresh session (this one was just rolled back). A row
        that was never committed does not exist and nothing happens."""
        if pending_id is None:
            return
        try:
            await followups.settle(pending_id, state=state, error_code=code,
                                   error_detail=type(exc).__name__)
        except Exception as settle_exc:  # noqa: BLE001 - the sweeper will close it
            logger.warning("could not settle disposition follow-up: %s",
                           type(settle_exc).__name__)

    # DEF-005 §7 — the guard spans the WHOLE chain including the audit write,
    # so a duplicate for the same finding is refused (409, fixed message)
    # rather than starting a second promotion/reconciliation. The terminal
    # refusal inside apply_disposition stays the FIRST check once the guard is
    # held (§8): a settled finding is refused before any side effect.
    # Deferred processing: the guard also takes the delivery's decision slot,
    # on its own connection. Passed by context so the guard's call (pinned by
    # tests/test_def005_disposition_inflight_guard.py) stays exactly as it was.
    _GUARD_DECISION_INTAKE.set(issue_facts["intake_id"] if deferred else None)
    # Synchronous save with the follow-up table present: the guard also holds
    # the delivery's promotion/reconciliation lock, shared. Table absent (the
    # migration was never applied): nothing extra is taken.
    _GUARD_SYNC_INTAKE.set(
        issue_facts["intake_id"]
        if (not deferred and await followups.store_present(db)) else None)
    async with _issue_disposition_guard(issue.id):
        try:
            if apply is not None:
                # curation.DISPOSITION_DECISIONS are the same words in lower case
                # (accept, reject, correct, confirm_existing, ...).
                if deferred:
                    result = await apply(db, issue.id, decision=decision.lower(),
                                         reason=body.reason.strip(), actor=actor,
                                         corrected_value=body.corrected_value,
                                         actor_id=actor_id, pending_row=pending_row,
                                         defer_consequences=True)
                else:
                    result = await apply(db, issue.id, decision=decision.lower(),
                                         reason=body.reason.strip(), actor=actor,
                                         corrected_value=body.corrected_value,
                                         actor_id=actor_id)
                path = "curation.apply_disposition"
            else:
                result = await _fallback_apply_disposition(
                    db, issue, decision=decision, reason=body.reason.strip(),
                    actor=actor, corrected_value=body.corrected_value)
                path = "delivery_routes._fallback_apply_disposition"
        except curation.CorrectionRefused as exc:
            await db.rollback()
            await _close_pending(fum.STATE_REFUSED, followups.CODE_DECISION_REFUSED, exc)
            if str(exc) == curation.TERMINAL_FINDING_MESSAGE:
                # The attempt is itself evidence; the finding is not touched. The
                # rollback expired every row in the session, the caller's own
                # user row included, so the actor is the pair captured above.
                from types import SimpleNamespace
                actor_facts = SimpleNamespace(id=actor_id, email=actor)
                await _audit(db, "analyst_disposition_refused", actor_facts, request, {
                    **issue_facts, "decision": decision,
                    "refusal": "terminal_finding",
                    "correlation_id": request_context.correlation_id(),
                })
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            # Includes identifier_decisions.IdentifierAlreadyRegistered (409) and
            # the value/conflict refusals (422) from the decision gate.
            await db.rollback()
            await _close_pending(fum.STATE_REFUSED, followups.CODE_DECISION_REFUSED, exc)
            from app.tefca_registry.rce import identifier_decisions as _idd
            if isinstance(exc, _idd.IdentifierAlreadyRegistered):
                raise HTTPException(409, str(exc))
            raise HTTPException(422, str(exc))
        except IntegrityError as exc:
            await db.rollback()
            await _close_pending(fum.STATE_REFUSED, followups.CODE_DECISION_REFUSED, exc)
            raise HTTPException(409, "A concurrent change was recorded for this record; "
                                     "refresh and review the current state.")
        except Exception as exc:  # noqa: BLE001 - re-raised; only the row is closed
            if pending_id is not None:
                try:
                    await db.rollback()
                except Exception as rollback_exc:  # noqa: BLE001
                    logger.warning("rollback after a failed disposition failed: %s",
                                   type(rollback_exc).__name__)
                # The decision may already be recorded (a failure after the
                # last commit). If so only its delivery work is missing and it
                # is queued; otherwise the row is FAILED. Never replayed.
                try:
                    await followups.close_after_request_error(
                        pending_id, issue_uuid, error_detail=type(exc).__name__)
                except Exception as settle_exc:  # noqa: BLE001 - the sweeper will close it
                    logger.warning("could not settle disposition follow-up: %s",
                                   type(settle_exc).__name__)
            raise

        processing = None
        if pending_id is not None:
            # The decision is committed. Now say what became of the delivery
            # work: QUEUED for the worker when a record status changed,
            # NOT_REQUIRED otherwise. Persisted BEFORE the request is answered.
            processing = await followups.settle(
                pending_id,
                state=(fum.STATE_QUEUED if result.get("consequence_deferred")
                       else fum.STATE_NOT_REQUIRED),
                record_status_before=result.get("record_status_before"),
                record_status_after=result.get("record_status_after"),
                decision_result=_stored_decision_result(result, decision))

        await _audit(db, "analyst_disposition", user, request, {
            "issue_id": str(issue.id), "issue_code": issue.issue_code,
            "intake_id": str(issue.source_intake_id),
            "source_record_id": (str(issue.source_record_id)
                                 if issue.source_record_id else None),
            "decision": decision, "reason": body.reason.strip(),
            "corrected_value_supplied": body.corrected_value is not None,
            "applied_by": path, "correlation_id": request_context.correlation_id(),
            **({"processing_id": processing["id"],
                "processing_state": processing["state"]} if processing else {}),
        })
    payload = {"issue_id": str(issue.id), "decision": decision,
               "applied_by": path, "result": result,
               "correlation": {"request_id": request_context.get("request_id")}}
    if processing is None:
        return payload
    payload["processing"] = processing
    return _processing_response(payload, processing)


#: The same key with a different decision is a client error, never a replay.
IDEMPOTENCY_KEY_REUSED_MESSAGE = (
    "This Idempotency-Key was already used for a different decision on this "
    "finding. Nothing was recorded. Refresh the finding and submit again.")


def _stored_decision_result(result: dict[str, Any], decision: str) -> dict[str, Any]:
    """What a replayed submission is told. States and references only - never
    the corrected value, the delivered value or the reviewer's text."""
    return {
        "issue_id": result.get("issue_id"), "issue_code": result.get("issue_code"),
        "decision": decision, "resolution": result.get("resolution"),
        "registry_changed": bool(result.get("registry_changed")),
        "correction_applied": result.get("correction") is not None,
        "record_status_before": result.get("record_status_before"),
        "record_status_after": result.get("record_status_after"),
        "hold_released": bool(result.get("hold_released")),
        "record_status_changed": bool(result.get("record_status_changed")),
        "consequence_deferred": bool(result.get("consequence_deferred")),
        # The correction was applied to a record that was ALREADY promoted:
        # the registry entity predates it and promotion does not revisit it.
        "correction_on_promoted_record": bool(
            (result.get("correction") or {}).get("record_already_promoted")),
    }


def _processing_response(payload: dict[str, Any], processing: dict[str, Any]):
    """202 while delivery processing is outstanding; 200 once nothing is.

    202 means exactly "accepted, not finished": the decision is recorded and
    durable, and the promotion/reconciliation it requires has not completed.
    A client must not present it as a completed save.
    """
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=202 if processing.get("pending") else 200,
                        content=jsonable_encoder(payload))


def _replayed_disposition_response(row):
    """Answer a repeated submission from the stored row. Applies nothing."""
    from app.tefca_registry.rce import disposition_followup_models as fum
    from app.tefca_registry.rce import disposition_followups as followups

    processing = followups.dto(row)
    if row.state == fum.STATE_RECEIVED:
        # The first submission is STILL being applied (or died and has not been
        # swept yet). Nothing is known to be recorded, so this must not read
        # as an accepted decision: the same refusal a duplicate without a key
        # receives. The client asks again; it then gets the settled row.
        refusal = HTTPException(409, DISPOSITION_IN_FLIGHT_MESSAGE)
        refusal.code = DISPOSITION_IN_FLIGHT_CODE
        raise refusal
    if row.state in (fum.STATE_REFUSED,) or (
            row.state == fum.STATE_FAILED
            and row.error_code in (followups.CODE_DECISION_INTERRUPTED,
                                   followups.CODE_DECISION_ERROR)):
        refusal = HTTPException(409, processing["safe_explanation"])
        raise refusal
    payload = {"issue_id": str(row.issue_id) if row.issue_id else None,
               "decision": row.decision, "applied_by": "replayed",
               "replayed": True, "result": row.decision_result,
               "processing": processing,
               "correlation": {"request_id": request_context.get("request_id")}}
    return _processing_response(payload, processing)


@router.get("/disposition-processing/{processing_id}",
            summary="State of the delivery processing that follows one analyst decision")
async def get_disposition_processing(
    processing_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    from app.tefca_registry.rce import disposition_followups as followups

    row_id = _as_uuid(processing_id)
    row = await followups.get(db, row_id) if row_id else None
    if row is None:
        raise HTTPException(404, "No such processing record.")
    return {"processing": followups.dto(row),
            "delivery": await followups.summary(db, row.intake_id),
            "correlation": {"request_id": request_context.get("request_id")}}


@router.get("/deliveries/{intake_id}/disposition-processing",
            summary="Analyst decisions whose delivery processing is pending or failed")
async def list_disposition_processing(
    intake_id: str,
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    from app.tefca_registry.rce import disposition_followups as followups

    intake = await _intake_or_404(db, intake_id)
    summary = await followups.summary(db, intake.id)
    items = (await followups.list_for_intake(db, intake.id, limit=limit)
             if summary.get("store_present") else [])
    return {"intake_id": str(intake.id), "summary": summary, "items": items,
            "deferred_processing_enabled": followups.enabled(),
            "correlation": {"request_id": request_context.get("request_id")}}


@router.post("/disposition-processing/{processing_id}/retry",
             summary="Retry the delivery processing of a failed record (never the decision)")
async def retry_disposition_processing(
    processing_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
):
    from app.tefca_registry.rce import disposition_followups as followups

    row_id = _as_uuid(processing_id)
    if row_id is None:
        raise HTTPException(404, "No such processing record.")
    actor = getattr(user, "email", None) or "SYSTEM"
    try:
        processing = await followups.retry(db, row_id, actor=actor)
    except followups.FollowupRefused as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from exc
    await _audit(db, "disposition_processing_retry_requested", user, request, {
        "processing_id": processing["id"], "intake_id": processing["intake_id"],
        "issue_id": processing["issue_id"],
        "correlation_id": request_context.correlation_id(),
    })
    return _processing_response(
        {"processing": processing,
         "correlation": {"request_id": request_context.get("request_id")}}, processing)


async def _fallback_apply_disposition(db, issue, *, decision: str, reason: str,
                                      actor: str, corrected_value: Optional[str]
                                      ) -> Dict[str, Any]:
    """Used only while `curation.apply_disposition` (lane P) is absent.

    Maps the decision onto the Issue Ledger's existing resolution transition,
    applies an APPROVED correction when a corrected value is supplied, and
    re-derives the record's HELD state. It does NOT append an
    rce_disposition_events row or re-promote: those belong to lane P's
    implementation and the response says so (`fallback: true`).
    """
    from app.tefca_registry.rce import curation
    from app.tefca_registry.rce import models as m

    if curation.is_terminal_resolution(issue.resolution):
        raise curation.CorrectionRefused(curation.TERMINAL_FINDING_MESSAGE)
    to_status = _FALLBACK_TRANSITION.get(decision.upper())
    if to_status is None:
        raise ValueError(f"decision must be one of {list(ISSUE_DECISIONS)}")
    if decision.upper() == "CORRECT" and corrected_value is None:
        raise ValueError("CORRECT requires corrected_value")
    if corrected_value is not None and to_status == "APPROVED":
        issue.suggested_value = corrected_value
        await db.flush()
    transition = await curation.transition_issue(
        db, issue.id, to_status=to_status, actor=actor, notes=reason)
    applied = None
    if corrected_value is not None and to_status == "APPROVED":
        applied = await curation.apply_correction(db, issue.id, actor=actor)
    hold = await curation.recompute_hold_status(db, issue.source_intake_id)
    return {"fallback": True, "transition": transition, "applied": applied,
            "hold_status": hold,
            "note": ("curation.apply_disposition is not available in this build; "
                     "the Issue Ledger transition was applied and the record's "
                     "hold state re-derived. No disposition event was appended.")}


# ═══ identifier decisions ════════════════════════════════════════════════════

class IdentifierDecisionBody(BaseModel):
    entity_id: str = Field(..., min_length=32, max_length=36)
    identifier_type: str = Field(..., min_length=1, max_length=32)
    decision: str = Field(..., min_length=1, max_length=32,
                          description="|".join(d for d in tm.IDENTIFIER_DECISIONS
                                               if d != "CONFLICT_RAISED"))
    reason: str = Field(..., min_length=1, max_length=4000)
    selected_value: Optional[str] = Field(None, max_length=500)
    issue_id: Optional[str] = Field(None, max_length=36,
                                    description="The rce_issues row this decides, if known.")
    source_record_id: Optional[str] = Field(None, max_length=36,
                                            description="The delivered line, if known.")


async def _identifier_decision_slot(body: IdentifierDecisionBody,
                                    db: AsyncSession = Depends(get_db),
                                    user=Depends(require_role(EVIDENCE_ROLE))):
    """Deferred processing: one decision per delivery at a time, for this route
    too. Held for the whole request. The delivery is named by the finding or
    the delivered line the decision is about; a decision that names neither
    (the route allows it) is scoped to the delivery of the open conflict it
    answers. Resolved before anything is written."""
    from app.tefca_registry.rce import disposition_followups as followups
    from app.tefca_registry.rce import models as m

    intake_id = None
    issue_uuid, record_uuid = _as_uuid(body.issue_id), _as_uuid(body.source_record_id)
    if issue_uuid is not None:
        issue = await db.get(m.RceIssue, issue_uuid)
        intake_id = issue.source_intake_id if issue is not None else None
    if intake_id is None and record_uuid is not None:
        record = await db.get(m.RceSourceRecord, record_uuid)
        intake_id = record.source_intake_id if record is not None else None
    if intake_id is None:
        from app.tefca_registry.rce import identifier_decisions

        entity_uuid = _as_uuid(body.entity_id)
        if entity_uuid is not None:
            latest = await identifier_decisions.latest_event(
                db, entity_uuid, (body.identifier_type or "").strip().lower())
            if latest is not None and latest.decision == identifier_decisions.CONFLICT_RAISED:
                intake_id = latest.intake_id
    if not await followups.active(db):
        # Flag off: this route re-promotes and reconciles inline, so it is
        # refused while earlier decisions for the delivery are still being
        # processed (see `disposition_followups.pending_count`).
        blocked = await followups.admission_refusal(db, intake_id)
        if blocked is not None:
            refusal = HTTPException(409, blocked[1])
            refusal.code = blocked[0]
            raise refusal
        if intake_id is None or not await followups.store_present(db):
            yield None
            return
        # Held for the whole request, and the check repeated under it (see
        # `disposition_followups.synchronous_slot`).
        async with followups.synchronous_slot(intake_id) as held:
            blocked = (
                (followups.PROCESSING_PENDING_CODE, followups.PROCESSING_PENDING_MESSAGE)
                if not held else await followups.admission_refusal(db, intake_id))
            if blocked is not None:
                refusal = HTTPException(409, blocked[1])
                refusal.code = blocked[0]
                raise refusal
            yield None
        return
    if intake_id is None:
        yield None
        return
    async with followups.decision_slot(intake_id) as acquired:
        if not acquired:
            refusal = HTTPException(409, followups.DELIVERY_DECISION_BUSY_MESSAGE)
            refusal.code = followups.DELIVERY_DECISION_BUSY_CODE
            raise refusal
        yield intake_id


@router.post("/identifier-decisions",
             summary="Decide an identifier conflict raised by promotion")
async def post_identifier_decision(
    body: IdentifierDecisionBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(EVIDENCE_ROLE)),
    _decision_slot=Depends(_identifier_decision_slot),
):
    """Append the decision; then release the hold, re-promote and re-snapshot.

    Only CONFIRM_SUBMITTED changes the registry, and it does so inside
    `identifier_decisions.decide` with a version row and an audit row. The
    follow-up steps are reported individually: a re-promotion that could not
    run is a fact the analyst needs, not a reason to lose the decision.
    """
    from app.tefca_registry import models as reg
    from app.tefca_registry.rce import curation, identifier_decisions

    if not body.reason.strip():
        raise HTTPException(422, "A reason is required for every decision.")
    entity_uuid = _as_uuid(body.entity_id)
    if entity_uuid is None:
        raise HTTPException(422, "entity_id must be a uuid")
    # Validate the whole body (422) before looking anything up (404).
    decision = body.decision.strip().upper()
    if decision not in tm.IDENTIFIER_DECISIONS or decision == "CONFLICT_RAISED":
        raise HTTPException(422, "decision must be one of " + str(
            [d for d in tm.IDENTIFIER_DECISIONS if d != "CONFLICT_RAISED"]))
    for name in ("issue_id", "source_record_id"):
        if getattr(body, name) is not None and _as_uuid(getattr(body, name)) is None:
            raise HTTPException(422, f"{name} must be a uuid")
    entity = await db.get(reg.TefcaRegEntity, entity_uuid)
    if entity is None:
        raise HTTPException(404, f"No entity {body.entity_id}")

    actor = getattr(user, "email", None) or "SYSTEM"
    actor_id = getattr(user, "id", None)
    from sqlalchemy.exc import IntegrityError
    try:
        decided = await identifier_decisions.decide(
            db, entity_id=entity_uuid, identifier_type=body.identifier_type.strip().lower(),
            decision=decision, reason=body.reason.strip(),
            actor=actor, actor_id=actor_id, selected_value=body.selected_value,
            issue_id=_as_uuid(body.issue_id), source_record_id=_as_uuid(body.source_record_id))
    except identifier_decisions.IdentifierAlreadyRegistered as exc:
        await db.rollback()
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(422, str(exc))
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "A concurrent decision was recorded for this "
                                 "identifier; refresh and review the current state.")

    event = decided["event"]
    intake_id = _as_uuid(event.get("intake_id"))
    follow_up: Dict[str, Any] = {"hold_recomputed": None, "repromotion": None,
                                 "snapshot": None}
    from app.tefca_registry.rce import disposition_followup_models as fum
    from app.tefca_registry.rce import disposition_followups as followups

    releasing = bool(decided.get("releases_hold") and intake_id is not None)
    pending_id = None
    if releasing and await followups.active(db):
        # Added to the session BEFORE the first commit below, so the decision
        # event and the accepted delivery work are persisted together. The
        # attribution stays SYSTEM: that is what this route's re-promotion has
        # always written (`_repromote` passes no human attribution).
        pending = followups.new_row(
            kind=fum.KIND_IDENTIFIER_DECISION, intake_id=intake_id,
            issue_id=_as_uuid(body.issue_id),
            source_record_id=_as_uuid(body.source_record_id),
            decision=decision, reason=body.reason.strip(), actor=actor,
            actor_id=actor_id, attribution=fum.ATTRIBUTION_SYSTEM,
            idempotency_key=None, payload_fingerprint=None)
        db.add(pending)
        pending_id = pending.id
    processing = None
    if releasing:
        try:
            scoped_record = (_as_uuid(event.get("source_record_id"))
                             or _as_uuid(body.source_record_id))
            if pending_id is not None and scoped_record is not None:
                # Deferred path: this record only, guarded (see
                # `disposition_followups.rederive_record_hold`).
                follow_up["hold_recomputed"] = await followups.rederive_record_hold(
                    db, intake_id, scoped_record)
            else:
                follow_up["hold_recomputed"] = await curation.recompute_hold_status(db, intake_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("hold recompute failed after identifier decision: %s",
                           type(exc).__name__, exc_info=True)
            await db.rollback()
            follow_up["hold_recomputed"] = {"error_class": type(exc).__name__}
        if pending_id is not None:
            processing = await followups.settle(pending_id, state=fum.STATE_QUEUED)
        if processing is not None:
            deferred_note = {"ran": False, "deferred": True,
                             "processing_id": processing["id"]}
            follow_up["repromotion"] = dict(deferred_note)
            follow_up["snapshot"] = dict(deferred_note)
        else:
            # Flag off, or the row was lost with a rolled-back recompute: the
            # original inline behaviour, unchanged.
            follow_up["repromotion"] = await _repromote(db, intake_id, actor, actor_id)
            follow_up["snapshot"] = await _try_persist_snapshot(db, intake_id, actor)
    else:
        await db.commit()

    await _audit(db, "identifier_decision", user, request, {
        "entity_id": str(entity_uuid), "identifier_type": body.identifier_type,
        "decision": decision, "reason": body.reason.strip(),
        "issue_id": body.issue_id, "source_record_id": body.source_record_id,
        "intake_id": str(intake_id) if intake_id else None,
        "registry_changed": decided.get("registry_changed"),
        "correlation_id": request_context.correlation_id(),
        **({"processing_id": processing["id"],
            "processing_state": processing["state"]} if processing else {}),
    })
    payload = {"decision": decided, "follow_up": follow_up,
               "correlation": {"request_id": request_context.get("request_id")}}
    if processing is None:
        return payload
    payload["processing"] = processing
    return _processing_response(payload, processing)


async def _repromote(db, intake_id, actor, actor_id) -> Dict[str, Any]:
    try:
        from app.tefca_registry.rce.promotion import promote_delivery
        result = await promote_delivery(db, intake_id, actor=actor, actor_id=actor_id)
        return {"ran": True, "result": result}
    except Exception as exc:  # noqa: BLE001 - reported, never hidden
        logger.warning("re-promotion after identifier decision failed: %s",
                       type(exc).__name__, exc_info=True)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {"ran": False, "error_class": type(exc).__name__}


async def _try_persist_snapshot(db, intake_id, actor) -> Dict[str, Any]:
    """Re-run reconciliation and persist a DISPOSITION-triggered snapshot.

    `reconciliation.persist_snapshot` needs the fresh `reconcile_delivery`
    result (the snapshot IS that result, hashed), so both are run here. A
    failure is reported, never hidden, and never loses the decision.
    """
    from app.tefca_registry.rce import delivery_jobs as jobs
    from app.tefca_registry.rce import reconciliation

    job = await jobs.job_for_intake(db, intake_id)
    if job is None:
        return {"ran": False, "note": "no delivery job for this intake"}
    try:
        result = await reconciliation.reconcile_delivery(db, intake_id)
        snapshot = await reconciliation.persist_snapshot(
            db, intake_id, result, job_id=job.id, actor=actor, trigger="DISPOSITION")
        return {"ran": True, "passed": bool(result.get("passed")),
                "snapshot": snapshot.to_dict() if hasattr(snapshot, "to_dict") else snapshot}
    except Exception as exc:  # noqa: BLE001
        logger.warning("snapshot after identifier decision failed: %s",
                       type(exc).__name__, exc_info=True)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {"ran": False, "error_class": type(exc).__name__}


# ── audit ────────────────────────────────────────────────────────────────────

async def _audit(db, action: str, user, request, metadata: Dict[str, Any]
                 ) -> None:
    """Record an act. Never the delivered data, only the act."""
    try:
        from app.tefca_registry import audit as reg_audit

        actor_id, actor_email = reg_audit.actor_of(user)
        reg_audit.record(db, action, actor_id=actor_id,
                         actor_email=actor_email,
                         ip_address=_client_ip(request), metadata=metadata)
        await db.commit()
    except Exception as exc:  # noqa: BLE001 — an audit write must not fail the act
        logger.warning("could not audit %s: %s", action, type(exc).__name__)


# ═══ September 2026 — delta, presence, staleness, relationship history ═══════

@router.get("/deliveries/{intake_id}/delta",
            summary="Persisted per-id delta against the previous delivery")
async def delivery_delta_route(
    intake_id: str,
    classification: Optional[str] = Query(None, description="ADDED|MODIFIED|UNCHANGED|NOT_PRESENT"),
    material_only: bool = Query(False),
    limit: int = Query(200, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    """Counts at viewer floor; records (which carry delivered values in
    `field_changes`) only at the evidence floor."""
    from sqlalchemy import func, select
    from app.tefca_registry.rce import snapshot_models as sm

    intake = await _intake_or_404(db, intake_id)
    base = select(sm.RceDeliveryDelta).where(sm.RceDeliveryDelta.current_intake_id == intake.id)
    counts = dict((c, int(n)) for c, n in (await db.execute(
        select(sm.RceDeliveryDelta.classification, func.count())
        .where(sm.RceDeliveryDelta.current_intake_id == intake.id)
        .group_by(sm.RceDeliveryDelta.classification))).all())
    material = int((await db.execute(
        select(func.count()).select_from(sm.RceDeliveryDelta)
        .where(sm.RceDeliveryDelta.current_intake_id == intake.id,
               sm.RceDeliveryDelta.material.is_(True)))).scalar() or 0)
    previous_id = (await db.execute(
        select(sm.RceDeliveryDelta.previous_intake_id)
        .where(sm.RceDeliveryDelta.current_intake_id == intake.id).limit(1))).scalar_one_or_none()
    from app.tefca_registry.rce import delivery_delta as _dd
    from app.tefca_registry.rce import models as _m
    from app.tefca_registry.rce import snapshot_effects as se
    snap = await se.snapshot_state(db, intake.id)
    previous_intake = await db.get(_m.RceSourceIntake, previous_id) if previous_id else None
    current_facts = _dd.intake_facts(intake)
    predecessor_facts = _dd.intake_facts(previous_intake) if previous_intake is not None else None
    comparability = _dd.assess_comparability(current_facts, predecessor_facts)
    out: Dict[str, Any] = {
        "intake_id": str(intake.id),
        # Additive (2026-10-13): WHAT the predecessor is, and whether the pair is
        # comparable. The persisted counts below are unchanged and are a
        # month-over-month change only when comparability.status is COMPARABLE.
        "current": current_facts,
        "predecessor": predecessor_facts,
        "comparability": comparability,
        "baseline_candidates": (await _dd.comparable_baseline_candidates(db, intake)
                                if comparability["status"] == "NOT_COMPARABLE" else []),
        "previous_intake_id": str(previous_id) if previous_id else None,
        "state": "COMPARED" if previous_id else "BASELINE_OR_NOT_COMPUTED",
        # PENDING / FAILED / ROLLED_BACK deltas are evidence about the delivery,
        # not the current state; the status says which.
        "snapshot_status": snap.get("status"),
        "snapshot_effective": bool(snap.get("effective")),
        "counts": counts, "material_changes": material,
        "records": None,
        "availability": {"records": AVAILABLE if role_at_least(user, EVIDENCE_ROLE)
                         else REQUIRES_REVIEWER},
    }
    if not role_at_least(user, EVIDENCE_ROLE):
        return out
    if classification:
        base = base.where(sm.RceDeliveryDelta.classification == classification.upper())
    if material_only:
        base = base.where(sm.RceDeliveryDelta.material.is_(True))
    rows = (await db.execute(base.order_by(sm.RceDeliveryDelta.rce_org_oid)
                             .limit(limit).offset(offset))).scalars().all()
    out["records"] = [{
        "rce_org_oid": r.rce_org_oid, "classification": r.classification,
        "material": bool(r.material), "changed_fields": r.changed_fields,
        "field_changes": r.field_changes, "previous_sha256": r.previous_sha256,
        "current_sha256": r.current_sha256,
        "current_source_record_id": str(r.current_source_record_id) if r.current_source_record_id else None,
    } for r in rows]
    out["limit"], out["offset"] = limit, offset
    return out


@router.get("/deliveries/{intake_id}/stale-marks",
            summary="ARC results marked stale by this delivery (unresolved first)")
async def delivery_stale_marks_route(
    intake_id: str,
    include_resolved: bool = Query(False),
    limit: int = Query(200, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    from sqlalchemy import func, select
    from app.tefca_registry.rce import snapshot_models as sm

    from app.tefca_registry.rce import snapshot_effects as se

    intake = await _intake_or_404(db, intake_id)
    snap = await se.snapshot_state(db, intake.id)
    resolved_ids = select(sm.ArcStaleMark.resolves_mark_id).where(
        sm.ArcStaleMark.kind == "RESOLVED", sm.ArcStaleMark.resolves_mark_id.isnot(None))
    q = select(sm.ArcStaleMark).where(sm.ArcStaleMark.intake_id == intake.id,
                                      sm.ArcStaleMark.kind == "STALE")
    if not snap.get("effective"):
        # Not a current view: a pending/failed/rolled-back snapshot's marks are
        # listed as evidence only, flagged, and never counted as current.
        rows = (await db.execute(q.order_by(sm.ArcStaleMark.marked_at.desc())
                                 .limit(limit).offset(offset))).scalars().all()
        return {"intake_id": str(intake.id), "snapshot_status": snap.get("status"),
                "snapshot_effective": False, "total": 0, "unresolved_by_reason": {},
                "evidence_only": [{"mark_id": str(r.id), "entity_id": str(r.entity_id),
                                   "review_id": r.review_id, "reason": r.reason}
                                  for r in rows],
                "limit": limit, "offset": offset}
    if not include_resolved:
        q = q.where(sm.ArcStaleMark.id.notin_(resolved_ids))
    total = int((await db.execute(select(func.count()).select_from(q.subquery()))).scalar() or 0)
    by_reason = dict((r, int(n)) for r, n in (await db.execute(
        select(sm.ArcStaleMark.reason, func.count())
        .where(sm.ArcStaleMark.intake_id == intake.id, sm.ArcStaleMark.kind == "STALE",
               sm.ArcStaleMark.id.notin_(resolved_ids))
        .group_by(sm.ArcStaleMark.reason))).all())
    rows = (await db.execute(q.order_by(sm.ArcStaleMark.marked_at.desc())
                             .limit(limit).offset(offset))).scalars().all()
    return {
        "intake_id": str(intake.id), "snapshot_status": snap.get("status"),
        "snapshot_effective": True, "total": total, "unresolved_by_reason": by_reason,
        "marks": [{
            "mark_id": str(r.id), "entity_id": str(r.entity_id), "review_id": r.review_id,
            "reason": r.reason, "changed_fields": r.changed_fields,
            "marked_at": r.marked_at.isoformat() if r.marked_at else None, "actor": r.actor,
        } for r in rows],
        "limit": limit, "offset": offset,
    }


@router.get("/entities/{entity_id}/relationship-history",
            summary="Current and historical parent edges of one entity, with observations")
async def entity_relationship_history_route(
    entity_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    from app.tefca_registry.rce import relationship_history as rh
    from app.tefca_registry.rce import snapshot_effects

    eid = _as_uuid(entity_id)
    if eid is None:
        raise HTTPException(404, f"No entity {entity_id}")
    out = await rh.history_for_entity(db, eid)
    out["stale"] = (await snapshot_effects.stale_for_entities(db, [eid])).get(str(eid), [])
    return out


# ═══ snapshot governance (P1-1): state, approval, retry ══════════════════════

@router.get("/deliveries/{intake_id}/snapshot",
            summary="The delivery's snapshot chain state and approval gates")
async def delivery_snapshot_state_route(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    from app.tefca_registry.rce import snapshot_effects as se

    intake = await _intake_or_404(db, intake_id)
    state = await se.snapshot_state(db, intake.id)
    gates = await se.approval_gates(db, intake.id)
    chain = await se.snapshot_chain(db, intake.id)
    current = await se.current_snapshot(db)
    return {
        "intake_id": str(intake.id), **state,
        "gates": gates["gates"], "approvable": bool(state.get("approvable") and gates["all"]),
        "reconciliation_snapshot_id": gates.get("reconciliation_snapshot_id"),
        "reconciliation_hash": gates.get("reconciliation_hash"),
        "is_current": bool(current.get("current")
                           and current["current"]["intake_id"] == str(intake.id)),
        "chain": [{"snapshot_id": str(r.id), "status": r.status,
                   "created_by": r.created_by, "created_at": r.created_at.isoformat(),
                   "approved_by": r.approved_by, "approved_role": r.approved_role,
                   "approved_at": r.approved_at.isoformat() if r.approved_at else None,
                   "approval_ref": r.approval_ref,
                   "reconciliation_snapshot_id": (str(r.reconciliation_snapshot_id)
                                                  if r.reconciliation_snapshot_id else None),
                   "reconciliation_hash": r.reconciliation_hash, "build_sha": r.build_sha,
                   "request_id": r.request_id, "correlation_id": r.correlation_id,
                   "supersedes_snapshot_id": (str(r.supersedes_snapshot_id)
                                              if r.supersedes_snapshot_id else None)}
                  for r in chain],
        "approval_role": se.SNAPSHOT_APPROVAL_ROLE,
    }


@router.get("/deliveries/{intake_id}/rollback-plan",
            summary="Read-only rehearsal of what a relationship rollback would do")
async def delivery_rollback_plan_route(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(DATA_OPERATIONS_ROLE)),
):
    """ROL workbook cases (Fail-NoRollbackUI): there is no UI button that
    mutates a relationship rollback, by design -- `scripts/rce_snapshot_rollback.py`
    is the operator-run tool, gated to Data Operations (program_manager)+,
    and `--apply` needs a `DATABASE_URL` that only resolves inside the
    container. This endpoint reuses that SAME read-only planning logic
    (`relationship_history.compensate_snapshot(..., apply=False)` -- it
    never writes, same fail-closed role/reason checks as the real tool) so a
    reviewer can see what a rollback of THIS delivery would restore/retire
    before an operator ever runs `--apply`. It is a rehearsal, not an
    action: there is no corresponding POST/apply route here."""
    from app.tefca_registry.rce import relationship_history as rh

    intake = await _intake_or_404(db, intake_id)
    try:
        plan = await rh.compensate_snapshot(
            db, intake.id, actor=getattr(user, "email", None) or "SYSTEM",
            role=getattr(user, "role", ""), reason="read-only rehearsal view",
            apply=False)
    except rh.RollbackRefused as exc:
        raise HTTPException(409, str(exc))
    return {"intake_id": str(intake.id), "rehearsal": True,
            "note": ("This is a read-only rehearsal of what a relationship rollback "
                     "would do. It changes nothing. Applying a rollback is an "
                     "operator-run action (scripts/rce_snapshot_rollback.py --apply), "
                     "never a button in this UI."),
            **plan}


@router.post("/deliveries/{intake_id}/snapshot/approve",
             summary="Approve the delivery's snapshot (QA lead or above; after reconciliation)")
async def delivery_snapshot_approve_route(
    intake_id: str,
    approval_ref: str = Form(..., min_length=3, max_length=120),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("qalead")),
):
    """Append-only: writes the APPROVED successor row, never edits. Refused
    (409) unless every gate holds: effects completed (PENDING tip), the
    persisted reconciliation snapshot PASSED with a hash after the effects,
    the live reconciliation passes now, and the approver is neither the
    system nor the delivery's registrant."""
    from app.tefca_registry import audit as reg_audit
    from app.tefca_registry.rce import snapshot_effects as se

    from app.tefca_registry.rce import disposition_followups as followups

    intake = await _intake_or_404(db, intake_id)
    # The gates read "is any analyst decision still unprocessed?" and "which
    # reconciliation snapshot is the latest?" and the approval then pins that
    # snapshot. Held from the first read to the commit (2026-11-19), the
    # delivery lock keeps the worker from completing decisions and writing a
    # newer snapshot in between, so an approval cannot pin a reconciliation
    # that predates decisions it reported as processed. Refused, not waited for.
    async with followups.delivery_lock(intake.id) as slot:
        if not slot.acquired:
            raise HTTPException(409, followups.DELIVERY_BUSY_MESSAGE)
        try:
            result = await se.approve_delivery_snapshot(db, intake.id, user=user,
                                                        approval_ref=approval_ref, commit=False)
        except se.ApprovalRefused as exc:
            raise HTTPException(409, str(exc))
        actor_id, actor_email = reg_audit.actor_of(user)
        reg_audit.record(db, "source_snapshot_approved", None, actor_id=actor_id,
                         actor_email=actor_email,
                         metadata={"source_intake_id": str(intake.id),
                                   "actor_role": getattr(user, "role", None),
                                   "snapshot_id": result["snapshot_id"],
                                   "reconciliation_snapshot_id": result["reconciliation_snapshot_id"],
                                   "reconciliation_hash": result["reconciliation_hash"],
                                   "approval_ref": approval_ref,
                                   "build_sha": request_context.build_sha(),
                                   "request_id": request_context.get("request_id")})
        await db.commit()
    return result


@router.post("/deliveries/{intake_id}/snapshot-date",
             summary="Record the delivery's population (snapshot) date with its basis (Program Manager or above)")
async def delivery_snapshot_date_route(
    intake_id: str,
    request: Request,
    snapshot_date: str = Form(..., description="ISO date the publisher's extract represents (population date)."),
    basis: str = Form(..., min_length=10, max_length=2000,
                      description="What establishes the date: transmittal, publisher statement, file provenance "
                                  "note. Recorded verbatim in the audit row."),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("program_manager")),
):
    """Explicit, auditable operator confirmation of the snapshot date (NPI-001 1.4.0 reads it for the
    SOP s7 deadline assessment). It never changes `received_at` (the stated receipt date) and is
    refused when later than the receipt date or in the future. Append-only audit row
    `source_snapshot_date_recorded`; previously issued quality runs are not re-run."""
    from datetime import date as _date
    from app.tefca_registry.rce import snapshot_date as sd

    try:
        value = _date.fromisoformat(snapshot_date.strip()[:10])
    except ValueError:
        raise HTTPException(422, f"snapshot_date {snapshot_date!r} is not an ISO date (YYYY-MM-DD)")
    intake = await _intake_or_404(db, intake_id)
    # Lock and reload before reading the current value: serializes with the
    # delivery worker's registration-time write (see snapshot_date.lock_intake).
    intake = await sd.lock_intake(db, intake.id, via="operator route")
    if intake is None:  # deleted between the lookup and the lock
        raise HTTPException(404, f"No delivery {intake_id}")
    try:
        result = sd.record_snapshot_date(db, intake, snapshot_date=value, basis=basis, user=user,
                                         ip_address=request.client.host if request.client else None)
    except sd.SnapshotDateRefused as exc:
        raise HTTPException(409, str(exc))
    await db.commit()
    return result


@router.post("/deliveries/{intake_id}/snapshot-effects/retry",
             summary="Idempotently re-apply the snapshot effects after a failure")
async def delivery_snapshot_effects_retry_route(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(DATA_OPERATIONS_ROLE)),
):
    """Re-runs delta / presence / stale marks / PENDING registration. Every
    step is idempotent, so a partial earlier run is completed, not doubled.
    A FAILED tip is superseded by PENDING on success; on failure another
    FAILED row is NOT appended (idempotent) and 409 is returned."""
    from app.tefca_registry.rce import snapshot_effects as se
    from app.tefca_registry.rce.stage_events import safe_failure_text

    intake = await _intake_or_404(db, intake_id)
    actor = getattr(user, "email", None) or "SYSTEM"
    try:
        result = await se.apply_snapshot_effects(db, intake.id, actor=actor)
    except Exception as exc:  # noqa: BLE001
        await db.rollback()
        failure = await se.record_effects_failure(
            db, intake.id, actor=actor, error=safe_failure_text(exc, 1000))
        raise HTTPException(409, {"error": "snapshot_effects_failed",
                                  "detail": safe_failure_text(exc, 1000),
                                  "failure_record": failure})
    return result

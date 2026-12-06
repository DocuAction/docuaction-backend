"""
RCE pipeline API.

AREA 1 HAS NO MUTATING ROUTE
There is no PUT, PATCH or DELETE for a delivery or a source record anywhere in
this module. That is the second of the four immutability layers described in
`repository.py`, and it is enforced by absence rather than by a guard clause —
a route that does not exist cannot be called with the wrong arguments.

Issues DO mutate: an analyst resolving one is the workflow. Corrections mutate
Area 2, never Area 1.

ROLE FLOORS (remediation contract 2026-09-17, section 6)
The reads that return DELIVERED VALUES - source records, curated records, a
record's lineage and the Issue Ledger rows - sit at `reviewer`. A viewer keeps
the delivery list, the delivery metadata, integrity, runs, reconciliation and
the field map, none of which carries a Government data value. The synchronous
upload sits at `program_manager`, the same floor as the official registration
route, and is DEPRECATED in favour of it: it answers with `Deprecation`,
`Sunset` and `Link` headers and writes a registry audit row each time it is used.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import (APIRouter, Depends, File, HTTPException, Query, Request,
                     Response, UploadFile)
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.path_ids import known_uuid
from app.core.security import require_role

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tefca/rce", tags=["TEFCA RCE Pipeline"])

#: Floor for reads that return delivered values (contract section 6).
VALUES_ROLE = "reviewer"
#: The official registration route the synchronous upload is deprecated in favour of.
OFFICIAL_DELIVERY_ROUTE = "/api/tefca/rce/official-deliveries"
#: RFC 8594 Sunset for the synchronous upload. A date, so callers can plan.
SYNC_UPLOAD_SUNSET = "Wed, 31 Mar 2027 00:00:00 GMT"
DEPRECATION_HEADERS = {
    "Deprecation": "true",
    "Sunset": SYNC_UPLOAD_SUNSET,
    "Link": f'<{OFFICIAL_DELIVERY_ROUTE}>; rel="successor-version"',
}


def _client_ip(request: Request):
    # get_client_ip lives in app.core.client_ip, not app.core.security.
    #
    # This import named the wrong module. Because it is deferred to call time it
    # raised nothing at import, nothing at startup and nothing in any test that
    # merely imported the router — it failed only when a delivery was actually
    # uploaded, as an unhandled ImportError surfacing to the caller as a bare
    # HTTP 500. It was found by ingesting the real ONC delivery into DEV, and it
    # would have failed identically in production.
    from app.core.client_ip import get_client_ip
    return get_client_ip(request)


# ── P2 — deliveries ──────────────────────────────────────────────────────────

@router.post("/deliveries", summary="Upload an RCE delivery into immutable Area 1 "
                                    "(DEPRECATED: use /official-deliveries)",
             deprecated=True)
async def upload_delivery(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    delivery_label: Optional[str] = Query(None),
    delimiter: Optional[str] = Query(
        None, description="Declare the delimiter explicitly: | , or tab. "
                          "Omit to detect."),
    received_date: Optional[str] = Query(
        None, description="ISO date the delivery was RECEIVED (e.g. 2026-08-21) "
                          "when that differs from the upload date. Omit for now."),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("program_manager")),
):
    """Accept a delivery. Every line lands in Area 1 or the intake aborts.

    A byte-identical re-delivery is ACCEPTED as its own intake and linked to the
    earlier one — ONC may legitimately resend, and a rejected re-delivery would
    leave no record that it arrived.

    PROGRAM MANAGER (was contributor) and DEPRECATED. Establishing what the
    official Government source data IS belongs to the same floor as the
    official registration route; the `analyst -> contributor` alias let the
    analyst role do it here. Each use is audited (`rce_sync_upload_deprecated_used`)
    so the migration to the official route can be verified from the trail.
    """
    from app.api.routes import _scan_upload_or_reject
    from app.tefca_registry.rce.intake import IntakeError, ingest_delivery

    response.headers.update(DEPRECATION_HEADERS)
    await _audit_deprecated_use(db, user, request, file.filename)
    try:
        return await _upload_delivery_body(
            request, file, delivery_label, delimiter, received_date, db, user,
            _scan_upload_or_reject, IntakeError, ingest_delivery)
    except HTTPException as exc:
        # The refusal is still an answer from a deprecated route.
        exc.headers = {**(exc.headers or {}), **DEPRECATION_HEADERS}
        raise


async def _upload_delivery_body(request, file, delivery_label, delimiter, received_date,
                                db, user, _scan_upload_or_reject, IntakeError,
                                ingest_delivery):
    raw = await file.read()
    extension = (file.filename or "").rsplit(".", 1)[-1].lower() \
        if "." in (file.filename or "") else "csv"
    await _scan_upload_or_reject(db, user, request, raw, file.filename,
                                 extension, "rce_delivery")

    declared = {"pipe": "|", "comma": ",", "tab": "\t"}.get(
        (delimiter or "").lower(), delimiter)
    # The receipt date belongs to the record and is not always today: a
    # Government delivery can arrive well before anyone is authorised to load it.
    # Parsed strictly — a malformed date is refused rather than silently falling
    # back to now(), which would record a receipt date that is simply wrong.
    #
    # 2026-12-06: the same rules as the official registration route
    # (`receipt_time.normalise_received`). A value with a UTC offset is
    # converted to UTC and stored naive - before this it reached the driver as
    # an aware value and the intake INSERT failed (HTTP 500). A value without an
    # offset is stored as written, as before. Refused here, before
    # `ingest_delivery`, so a refused value stores nothing.
    from app.tefca_registry.rce import receipt_time
    try:
        received = receipt_time.normalise_received(received_date)
    except receipt_time.ReceivedDateRefused as exc:
        raise HTTPException(422, str(exc))
    received_at = received.value if received else None
    source_metadata = {"ip": _client_ip(request)}
    if received is not None:
        # What was submitted, kept on the intake's own row: this route has no
        # job row, and its only audit row is written before this body runs.
        source_metadata[receipt_time.SOURCE_METADATA_KEY] =             receipt_time.request_evidence(received)

    try:
        return await ingest_delivery(
            db, raw, filename=file.filename or "delivery",
            delivery_label=delivery_label, declared_delimiter=declared or None,
            received_by=getattr(user, "email", None) or "SYSTEM",
            received_at=received_at,
            source_metadata=source_metadata)
    except IntakeError as exc:
        raise HTTPException(422, str(exc))


@router.get("/deliveries", summary="List deliveries")
async def list_deliveries(
    limit: int = Query(50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    from app.tefca_registry.rce import repository as repo

    rows = await repo.list_intakes(db, limit=limit)
    return {"items": [{
        "id": str(r.id), "delivery_label": r.delivery_label,
        "original_filename": r.original_filename, "sha256": r.sha256,
        "file_size_bytes": r.file_size_bytes, "record_count": r.record_count,
        "delimiter": r.delimiter, "encoding": r.encoding,
        "encoding_anomaly": r.encoding_anomaly, "status": r.status,
        "received_at": r.received_at, "received_by": r.received_by,
        "duplicate_content": r.duplicate_content,
        "duplicate_of_intake_id": (str(r.duplicate_of_intake_id)
                                   if r.duplicate_of_intake_id else None),
    } for r in rows]}


@router.get("/deliveries/{intake_id}", summary="Delivery metadata and provenance")
async def get_delivery(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    from app.tefca_registry.rce import repository as repo

    intake_id = known_uuid(intake_id, "delivery")
    intake = await repo.get_intake(db, intake_id)
    if intake is None:
        raise HTTPException(404, f"No delivery {intake_id}")
    return {
        "id": str(intake.id), "delivery_label": intake.delivery_label,
        "original_filename": intake.original_filename,
        "storage_path": intake.storage_path, "sha256": intake.sha256,
        "file_size_bytes": intake.file_size_bytes, "delimiter": intake.delimiter,
        "encoding": intake.encoding, "encoding_anomaly": intake.encoding_anomaly,
        "line_terminator": intake.line_terminator, "headers": intake.headers,
        "schema_fingerprint": intake.schema_fingerprint,
        "record_count": intake.record_count, "status": intake.status,
        "received_at": intake.received_at, "received_by": intake.received_by,
        "source_metadata": intake.source_metadata,
        "duplicate_content": intake.duplicate_content,
        "duplicate_of_intake_id": (str(intake.duplicate_of_intake_id)
                                   if intake.duplicate_of_intake_id else None),
        "counts": {
            "source_records": await repo.count_source_records(db, intake.id),
            "promoted": await repo.count_source_records(
                db, intake.id, promotion_status="promoted"),
        },
    }


@router.get("/deliveries/{intake_id}/records", summary="Immutable source records")
async def list_records(
    intake_id: str,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    parse_status: Optional[str] = None,
    promotion_status: Optional[str] = None,
    include_raw: bool = Query(False, description="Include the raw delivered line"),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(VALUES_ROLE)),
):
    from app.tefca_registry.rce import repository as repo

    intake_id = known_uuid(intake_id, "delivery")
    rows = await repo.list_source_records(
        db, intake_id, limit=limit, offset=offset,
        parse_status=parse_status, promotion_status=promotion_status)
    return {"items": [{
        "id": str(r.id), "line_number": r.line_number,
        "record_sha256": r.record_sha256, "source_rce_id": r.source_rce_id,
        "tefcaid": r.tefcaid, "hcid": r.hcid, "npi": r.npi,
        "field_count": r.field_count, "parse_status": r.parse_status,
        "parse_note": r.parse_note, "promotion_status": r.promotion_status,
        "canonical_entity_id": (str(r.canonical_entity_id)
                                if r.canonical_entity_id else None),
        "parsed": r.parsed,
        **({"raw_line": r.raw_line} if include_raw else {}),
    } for r in rows], "count": len(rows), "offset": offset}


@router.get("/deliveries/{intake_id}/integrity",
            summary="Re-verify Area 1 has not been modified")
async def verify_integrity(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    """Re-hash the stored raw lines and the preserved file; report the verdict.

    VIEWER, deliberately. "Is the delivered evidence still what was delivered"
    is the question a reviewer or auditor most needs answered, and gating it
    above viewer would make it invisible to the role that exists to read
    evidence — the shape `test_no_tefca_read_endpoint_sits_above_the_viewer_floor`
    exists to prevent.

    What is NOT returned here: the storage path, the database role name, its
    privilege grid, and the remediation SQL. Those are infrastructure details
    that motivated an earlier reviewer-level floor; removing them is a better
    answer than raising the floor, because it lets the verdict reach the people
    who need it without disclosing how the store is laid out.
    `GET /deliveries/{id}` already carries the storage path for operators.
    """
    from app.tefca_registry.rce import repository as repo

    intake_id = known_uuid(intake_id, "delivery")
    hashes = await repo.verify_record_hashes(db, intake_id)
    stored = await repo.verify_stored_file(db, intake_id)
    immutability = await repo.verify_immutable(db)
    return {
        "records_checked": hashes["records_checked"],
        "record_hash_mismatches": hashes["mismatches"],
        "raw_lines_intact": hashes["intact"],
        "original_file_checked": stored.get("checked", False),
        "original_file_intact": stored.get("intact"),
        "database_immutability_enforced": immutability.get("enforced"),
        "immutability_note": immutability.get("note"),
        "verdict": (
            "Area 1 is intact: every stored raw line still hashes to the value "
            "recorded at intake, and the preserved original file is unchanged."
            if hashes["intact"] and stored.get("intact") is not False
            else "Area 1 integrity check FAILED — see the mismatch counts."
        ),
    }


# ── P3/P4 — processing ───────────────────────────────────────────────────────

@router.post("/deliveries/{intake_id}/quality-run",
             summary="Run the data-quality rule set over a delivery")
async def run_quality(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("contributor")),
):
    from app.tefca_registry.rce.quality_engine import run_quality_engine

    return await run_quality_engine(
        db, intake_id, executed_by=getattr(user, "email", None) or "SYSTEM")


@router.get("/deliveries/{intake_id}/runs", summary="Ingestion runs and rule history")
async def list_runs(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    from sqlalchemy import select
    from app.tefca_registry.rce import models as m

    intake_id = known_uuid(intake_id, "delivery")
    runs = (await db.execute(
        select(m.RceIngestionRun)
        .where(m.RceIngestionRun.source_intake_id == intake_id)
        .order_by(m.RceIngestionRun.started_at.desc()))).scalars().all()
    out = []
    for run in runs:
        rules = (await db.execute(
            select(m.RceRuleExecutionHistory)
            .where(m.RceRuleExecutionHistory.run_id == run.id)
            .order_by(m.RceRuleExecutionHistory.rule_id))).scalars().all()
        out.append({
            "id": str(run.id), "rule_set_version": run.rule_set_version,
            "rule_config_hash": run.rule_config_hash,
            "field_map_version": run.field_map_version,
            "started_at": run.started_at, "completed_at": run.completed_at,
            "records_evaluated": run.records_evaluated,
            "issues_generated": run.issues_generated,
            "run_status": run.run_status, "executed_by": run.executed_by,
            "rules": [{
                "rule_id": r.rule_id, "rule_version": r.rule_version,
                "category": r.rule_category,
                "records_evaluated": r.records_evaluated,
                "issues_generated": r.issues_generated,
                "execution_status": r.execution_status,
                "duration_ms": r.execution_duration_ms, "error": r.error,
            } for r in rules],
        })
    return {"items": out}


# ── P5 — Issue Ledger ────────────────────────────────────────────────────────

@router.get("/deliveries/{intake_id}/issues", summary="Issue Ledger for a delivery")
async def list_issues(
    intake_id: str,
    severity: Optional[str] = None,
    resolution: Optional[str] = None,
    rule_id: Optional[str] = None,
    correction_authority: Optional[str] = None,
    run_id: Optional[str] = Query(
        None, description="Issues from ONE specific quality run. Defaults to "
                          "the current (most recently completed) run."),
    all_runs: bool = Query(
        False, description="Return issues from EVERY quality run this delivery "
                           "has had. An audit view: counts will include "
                           "superseded assessments of the same records."),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(VALUES_ROLE)),
):
    from sqlalchemy import select
    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce.quality_engine import issue_summary
    from app.tefca_registry.rce.run_selection import current_run, issues_filter

    intake_id = known_uuid(intake_id, "delivery")

    # DEFAULT IS THE CURRENT RUN. A delivery may be quality-run more than once,
    # and each run writes a full set of issues; returning the union by default
    # would hand a caller the same records twice.
    current = await current_run(db, intake_id)
    stmt = select(m.RceIssue).where(
        issues_filter(intake_id, run_id=run_id, all_runs=all_runs))
    for column, value in (("severity", severity), ("resolution", resolution),
                          ("rule_id", rule_id),
                          ("correction_authority", correction_authority)):
        if value:
            stmt = stmt.where(getattr(m.RceIssue, column) == value)
    rows = (await db.execute(
        stmt.order_by(m.RceIssue.issue_code).limit(limit).offset(offset)
    )).scalars().all()
    return {
        "run_scope": ("all_runs" if all_runs
                      else ("run" if run_id else "current")),
        "current_run_id": str(current.id) if current else None,
        "summary": await issue_summary(db, intake_id, run_id=run_id,
                                       all_runs=all_runs),
        "items": [{
            "id": str(r.id), "issue_code": r.issue_code,
            "source_record_id": str(r.source_record_id) if r.source_record_id else None,
            "rule_id": r.rule_id, "rule_version": r.rule_version,
            "issue_type": r.issue_type, "severity": r.severity,
            "field_name": r.field_name, "original_value": r.original_value,
            "suggested_value": r.suggested_value,
            "suggested_confidence": r.suggested_confidence,
            "correction_authority": r.correction_authority,
            "description": r.description, "resolution": r.resolution,
            "resolved_by": r.resolved_by, "resolved_at": r.resolved_at,
            "qa_approved_by": r.qa_approved_by,
        } for r in rows],
        "count": len(rows), "offset": offset,
    }


class IssueTransition(BaseModel):
    to_status: str = Field(..., description="PROPOSED | UNDER_REVIEW | APPROVED | "
                                            "REJECTED | WAIVED | RESOLVED")
    notes: Optional[str] = None
    qa_actor: Optional[str] = Field(
        None, description="Required for QA_REQUIRED issues, and must differ "
                          "from the reviewer.")
    apply_now: bool = Field(
        False, description="Apply the correction immediately after APPROVED.")


@router.patch("/issues/{issue_id}", summary="Resolve or acknowledge an issue")
async def patch_issue(
    issue_id: str,
    body: IssueTransition,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("reviewer")),
):
    from app.tefca_registry.rce.curation import (
        CorrectionRefused, apply_correction, transition_issue)

    actor = getattr(user, "email", None) or "SYSTEM"
    try:
        result = await transition_issue(
            db, issue_id, to_status=body.to_status, actor=actor,
            notes=body.notes, qa_actor=body.qa_actor)
        if body.apply_now and body.to_status == "APPROVED":
            result["applied"] = await apply_correction(db, issue_id, actor=actor)
        return result
    except CorrectionRefused as exc:
        raise HTTPException(409, str(exc))


# ── P6/P7 — curation ─────────────────────────────────────────────────────────

@router.post("/deliveries/{intake_id}/curate",
             summary="Build Area 2 and apply AUTO_SAFE corrections")
async def curate(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("contributor")),
):
    from app.tefca_registry.rce.curation import curate_delivery

    return await curate_delivery(
        db, intake_id, curated_by=getattr(user, "email", None) or "SYSTEM")


@router.get("/deliveries/{intake_id}/curated", summary="Curated Working Dataset")
async def list_curated(
    intake_id: str,
    record_status: Optional[str] = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(VALUES_ROLE)),
):
    from sqlalchemy import select
    from app.tefca_registry.rce import models as m

    intake_id = known_uuid(intake_id, "delivery")
    stmt = select(m.RceCuratedRecord).where(
        m.RceCuratedRecord.source_intake_id == intake_id)
    if record_status:
        stmt = stmt.where(m.RceCuratedRecord.record_status == record_status)
    rows = (await db.execute(
        stmt.order_by(m.RceCuratedRecord.rce_org_oid).limit(limit).offset(offset)
    )).scalars().all()
    return {"items": [{
        "id": str(r.id), "source_record_id": str(r.source_record_id),
        "record_status": r.record_status, "status_reason": r.status_reason,
        "issue_count": r.issue_count, "correction_count": r.correction_count,
        "rce_org_oid": r.rce_org_oid, "tefcaid": r.tefcaid, "hcid": r.hcid,
        "npi": r.npi, "name": r.name, "entity_level": r.entity_level,
        "sequoia_org_type": r.sequoia_org_type,
        "org_node_type": r.org_node_type,
        "operational_status": r.operational_status,
        "is_test_record": r.is_test_record,
        "exchange_purposes": r.exchange_purposes,
        "canonical_entity_id": (str(r.canonical_entity_id)
                                if r.canonical_entity_id else None),
        "transformation_version": r.transformation_version,
    } for r in rows], "count": len(rows), "offset": offset}


@router.get("/curated/{curated_id}/lineage",
            summary="Full lineage: Area 1 → issues → corrections → Area 2 → registry")
async def lineage(
    curated_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(VALUES_ROLE)),
):
    from sqlalchemy import select
    from app.tefca_registry.rce import models as m

    curated_id = known_uuid(curated_id, "curated record")
    curated = await db.get(m.RceCuratedRecord, curated_id)
    if curated is None:
        raise HTTPException(404, f"No curated record {curated_id}")
    source = await db.get(m.RceSourceRecord, curated.source_record_id)
    # The lineage of a curated record is the assessment it was built from — the
    # current run — not every assessment the delivery has ever had.
    from app.tefca_registry.rce.run_selection import current_issues_filter

    issues = (await db.execute(
        select(m.RceIssue).where(
            current_issues_filter(curated.source_intake_id),
            m.RceIssue.source_record_id == curated.source_record_id))).scalars().all()
    corrections = (await db.execute(
        select(m.RceCorrectionDetail).where(
            m.RceCorrectionDetail.curated_record_id == curated.id))).scalars().all()
    # 2026-09-17: the append-only accounting for this line and the identifier
    # decisions about its entity (narrowed to this delivered line when the
    # events name it; the entity's whole history otherwise).
    from app.tefca_registry.rce import dispositions, identifier_decisions
    from app.tefca_registry.rce import traceability_models as tm

    disposition_history = await dispositions.history_for_record(db, curated.source_record_id)
    identifier_events = [r.to_dict() for r in (await db.execute(
        select(tm.TefcaIdentifierDecisionEvent)
        .where(tm.TefcaIdentifierDecisionEvent.source_record_id == curated.source_record_id)
        .order_by(tm.TefcaIdentifierDecisionEvent.identifier_type,
                  tm.TefcaIdentifierDecisionEvent.sequence))).scalars().all()]
    if not identifier_events and curated.canonical_entity_id is not None:
        identifier_events = await identifier_decisions.history(db, curated.canonical_entity_id)
    return {
        "disposition_history": disposition_history,
        "identifier_decisions": identifier_events,
        "area1": {
            "id": str(source.id), "line_number": source.line_number,
            "raw_line": source.raw_line, "record_sha256": source.record_sha256,
            "parse_status": source.parse_status,
        } if source else None,
        "issues": [{"issue_code": i.issue_code, "rule_id": i.rule_id,
                    "severity": i.severity, "resolution": i.resolution,
                    "correction_authority": i.correction_authority}
                   for i in issues],
        "corrections": [{"column": c.column_name,
                         "original_value": c.original_value,
                         "corrected_value": c.corrected_value,
                         "authority": c.correction_authority,
                         "reason": c.correction_reason,
                         "corrected_by": c.corrected_by,
                         "approval_actor": c.approval_actor}
                        for c in corrections],
        "area2": {"id": str(curated.id), "record_status": curated.record_status,
                  "transformation_version": curated.transformation_version},
        "registry_entity_id": (str(curated.canonical_entity_id)
                               if curated.canonical_entity_id else None),
    }


# ── P8 — promotion ───────────────────────────────────────────────────────────

@router.post("/deliveries/{intake_id}/promote",
             summary="Promote approved Area 2 records to the canonical registry")
async def promote(
    intake_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("reviewer")),
):
    from app.tefca_registry.rce import disposition_followups
    from app.tefca_registry.rce.promotion import promote_delivery

    # One promotion/reconciliation per delivery at a time (2026-11-18): if the
    # worker processing recorded analyst decisions holds the delivery, refuse
    # rather than overlap it or make the caller wait.
    async with disposition_followups.delivery_lock(intake_id) as slot:
        if not slot.acquired:
            raise HTTPException(409, disposition_followups.DELIVERY_BUSY_MESSAGE)
        # Accepted analyst decisions are promoted by the worker, which carries
        # each record's human attribution. A manual promotion here would take
        # the record first and write it as SYSTEM, so it waits for them.
        # The same holds for a decision whose processing FAILED and awaits a
        # retry: its record is released and unpromoted, and only the worker
        # carries its reviewer's attribution.
        blocked = await disposition_followups.admission_refusal(db, intake_id)
        if blocked is not None:
            refusal = HTTPException(409, blocked[1])
            refusal.code = blocked[0]
            raise refusal
        try:
            return await promote_delivery(
                db, intake_id, actor=getattr(user, "email", None) or "SYSTEM",
                actor_id=getattr(user, "id", None))
        except ValueError as exc:
            raise HTTPException(409, str(exc))


# ── P9/P10 — verification and classification ─────────────────────────────────

class VerifyRequest(BaseModel):
    entity_refs: List[str] = Field(default_factory=list)
    limit: int = Field(10, ge=1, le=500)


@router.post("/deliveries/{intake_id}/verify",
             summary="Run D1-D6, B1-B4 and tier routing over promoted entities")
async def verify(
    intake_id: str,
    body: VerifyRequest,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("program_manager")),
):
    """PROGRAM MANAGER, raised from contributor on independent review.

    `verify_and_classify` mints ReviewRecord rows — it decides WHAT ENTERS THE
    REVIEW QUEUE. At contributor, the contract Analyst (reviewer, level 4) could
    call it and choose their own review population outside the frozen per-QHIN
    sample. Shaping the population is the Program Manager's act; the analyst's
    act is the determination on cases they hold. The official path is
    `POST /api/tefca/workflow/deliveries/{id}/review-cycle`, which verifies the
    sample members; this route remains for an explicitly chosen supplementary
    run under the same authority.

    NO HELD FILTER (noted 2026-11-25, behaviour unchanged). The default
    selection below takes every promoted record of the delivery by reference
    order, whatever its `record_status`; the sampling frame's HELD exclusion
    (`qhin_sampling.resolve_qhin_strata`) does not apply here. A HELD record
    is therefore verified and classified through this route. Since the
    blank-NPI rule (`arc_pipeline.record_identity`) that includes a HELD
    record that submitted no NPI, which used to be refused. Do not use this
    route for an official delivery's classification run; use the review cycle.
    """
    from sqlalchemy import select
    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce.arc_pipeline import SamExtractEditionMismatch, verify_and_classify

    refs = list(body.entity_refs)
    if not refs:
        refs = list((await db.execute(
            select(m.RceCuratedRecord.rce_org_oid)
            .where(m.RceCuratedRecord.source_intake_id == intake_id,
                   m.RceCuratedRecord.canonical_entity_id.isnot(None))
            .order_by(m.RceCuratedRecord.rce_org_oid)
            .limit(body.limit))).scalars().all())
    try:
        return await verify_and_classify(
            db, refs, intake_id=intake_id,
            actor=getattr(user, "email", None) or "SYSTEM")
    except SamExtractEditionMismatch as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from exc


# ── P12 — reconciliation ─────────────────────────────────────────────────────

@router.get("/deliveries/{intake_id}/reconciliation",
            summary="Hard reconciliation gate: A–F populations must close exactly")
async def reconciliation(
    intake_id: str,
    recompute: bool = Query(
        False,
        description="Run the full live reconciliation instead of serving the "
                    "persisted snapshot. qalead or above: recomputation walks "
                    "every population (158 s measured on the 24,589-record "
                    "delivery) and is an explicit operation, not a page view."),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("viewer")),
):
    """QA108-20260927-009: an ordinary GET used to recompute the entire
    reconciliation on every call — correct, but 158 s on the September
    delivery, which makes a read into a denial-of-service on the worker. The
    default now serves the PERSISTED snapshot (the same numbers the snapshot
    check-constraint enforces, written by the governed persist path), shaped
    like the live result and labeled `source: persisted_snapshot`. Live
    recomputation remains available, explicitly, to qalead and above via
    `?recompute=true`. An intake with no snapshot yet falls back to the live
    computation unchanged — there is nothing persisted to serve."""
    from sqlalchemy import desc, select

    from app.core.security import role_at_least
    from app.tefca_registry.rce import traceability_models as _tm
    from app.tefca_registry.rce import repository as repo
    from app.tefca_registry.rce.reconciliation import reconcile_delivery, status_attribution

    # ORDER MATTERS. The qalead requirement for `recompute=true` is decided
    # first, from the caller alone - before the id is parsed or the delivery
    # looked up - exactly where it stood before the 2026-11-13 id checks were
    # added. A caller who may not recompute gets the same 403 for an existing,
    # an unknown and a malformed id, so the answer says nothing about which
    # deliveries exist.
    if recompute and not role_at_least(user, "qalead"):
        raise HTTPException(
            403, "Live reconciliation recomputation requires the qalead role; "
                 "the persisted snapshot is served without this flag.")

    # The address of a delivery that does not exist is a 404, as it is on
    # GET /deliveries/{id}. Without this, `reconcile_delivery` raised
    # ValueError("No intake ...") and the caller got a 500 (found 2026-11-13).
    intake_id = known_uuid(intake_id, "delivery")
    if await repo.get_intake(db, intake_id) is None:
        raise HTTPException(404, f"No delivery {intake_id}")

    if recompute:
        result = await reconcile_delivery(db, intake_id)
        result["source"] = "live_recompute"
        result["attribution"] = await status_attribution(db, intake_id, live_result=result)
        return result

    snap = (await db.execute(
        select(_tm.RceReconciliationSnapshot)
        .where(_tm.RceReconciliationSnapshot.intake_id == intake_id)
        .order_by(desc(_tm.RceReconciliationSnapshot.created_at),
                  desc(_tm.RceReconciliationSnapshot.sequence))
        .limit(1))).scalars().first()
    if snap is None:
        result = await reconcile_delivery(db, intake_id)
        result["source"] = "live_compute_no_snapshot"
        result["attribution"] = await status_attribution(db, intake_id, live_result=result)
        return result

    ev = snap.source_evidence or {}
    checks = list(snap.checks or [])
    accounted = (snap.created + snap.updated + snap.matched_unchanged
                 + snap.held + snap.rejected + snap.missing_key + snap.excluded)
    served = {
        "intake_id": str(intake_id),
        "passed": bool(snap.passed),
        "populations": ev.get("populations") or {},
        "curated_status_counts": ev.get("curated_status_counts") or {},
        "dispositions": ev.get("dispositions") or {},
        "equation": {
            "received": snap.received, "accounted": accounted,
            "created": snap.created, "updated": snap.updated,
            "matched_unchanged": snap.matched_unchanged, "held": snap.held,
            "rejected": snap.rejected, "missing_key": snap.missing_key,
            "excluded": snap.excluded,
        },
        "records_without_disposition": ev.get("records_without_disposition"),
        "identifier_conflicts": ev.get("identifier_conflicts") or {},
        "corrections": ev.get("corrections") or {},
        "report_links": ev.get("report_links") or {},
        "rule_execution": ev.get("rule_execution") or {},
        "dimensions": dict(snap.dimensions or {}),
        "checks": checks,
        "failed_checks": [c for c in checks if not c.get("passed")],
        "area1_integrity": {
            "record_hashes": ev.get("area1_record_hashes"),
            "note": ("As recorded when this snapshot was persisted. Live "
                     "immutability and stored-file state are re-evaluated only "
                     "on an explicit recomputation."),
        },
        "source": "persisted_snapshot",
        "snapshot": {
            "id": str(snap.id), "sequence": snap.sequence,
            "trigger": snap.trigger, "created_at": snap.created_at,
            "hash": snap.hash, "build_sha": snap.build_sha,
            "reconstructed": bool(snap.reconstructed),
        },
        # ADDITIVE (2026-11-26): `passed` above is the STORED snapshot's verdict.
        # This says so, and says what a live read finds now - see
        # `reconciliation.status_attribution`. No existing field changed.
        "note": ("Served from the persisted reconciliation snapshot — the same "
                 "equation the snapshot's database CHECK constraint enforces. "
                 "Pass ?recompute=true (qalead or above) to re-derive every "
                 "population live."),
    }
    # The live read comes LAST, after every stored value above has been read:
    # if it fails, the snapshot is still served, with a block that says the
    # live read could not be made. Nothing reads the session after this.
    try:
        served["attribution"] = await status_attribution(db, intake_id, snapshot=snap)
    except Exception as exc:  # noqa: BLE001 - reported, never hidden
        logger.warning("reconciliation status attribution unavailable: %s",
                       type(exc).__name__, exc_info=True)
        served["attribution"] = {
            "status_source": "persisted_snapshot", "passed_now": None,
            "live_read": "unavailable", "error_class": type(exc).__name__,
            "statement": ("The stored snapshot is served; the live read that "
                          "qualifies it could not be made, so whether the delivery "
                          "passes now is not established by this read.")}
    return served


class ManualSnapshotRequest(BaseModel):
    """Why an operator is pinning a fresh reconciliation now. Stored in the
    audit row; the snapshot itself records the facts, the reason records the
    intent."""

    reason: str = Field(..., min_length=10, max_length=2000,
                        description="Required. E.g. 'pin post-backfill state "
                                    "for the next labelled report revision'.")

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, v: str) -> str:
        # min_length counts raw characters, so ten spaces would pass and then
        # strip to an empty audit reason. Require ten non-whitespace-trimmed
        # characters of actual intent.
        if len(v.strip()) < 10:
            raise ValueError("reason must contain at least 10 non-whitespace "
                             "characters of intent")
        return v


@router.post("/deliveries/{intake_id}/reconciliation/snapshots",
             summary="Recompute reconciliation live and PERSIST it (trigger MANUAL)")
async def persist_manual_reconciliation_snapshot(
    intake_id: str,
    body: ManualSnapshotRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role("qalead")),
):
    """QA LEAD — the missing MANUAL leg of the snapshot vocabulary.

    `SNAPSHOT_TRIGGERS` has carried "MANUAL" since the vocabulary existed and
    the table's CHECK constraint accepts it — but no code path ever used it.
    Snapshots were written only as side-effects (pipeline completion,
    identifier dispositions, post-promotion findings), so after an evidence
    backfill or a catch-up batch run the PINNED snapshot could silently
    predate the current state: delivery-scoped reports (which pin the latest
    persisted snapshot by design — `report_snapshot.select_snapshot`) kept
    citing stale front-page reconciliation facts, exactly what happened to
    DA-ARC-2026-087 (pinned 2026-10-30, generated 2026-10-31).

    This is an explicit, audited operator act, not a page view: it runs the
    full live reconciliation (158 s measured on the 24,589-record delivery —
    same cost as `?recompute=true`, same qalead floor) and persists the
    result through the one existing writer (`reconciliation.persist_snapshot`,
    append-only, max-sequence+1, hashed, CHECK-constrained). It never edits
    or supersedes an earlier snapshot, never changes a report already
    generated, never adjudicates anything — a failing check stays failing in
    the new snapshot and on every report that pins it.
    """
    from app.tefca_registry.rce import delivery_jobs as jobs
    from app.tefca_registry.rce import reconciliation

    job = await jobs.job_for_intake(db, intake_id)
    if job is None:
        raise HTTPException(409, "No delivery job exists for this intake; a "
                                 "reconciliation snapshot must belong to one.")

    actor = getattr(user, "email", None) or "SYSTEM"
    from sqlalchemy.exc import IntegrityError

    from app.tefca_registry.rce import disposition_followups

    # One promotion/reconciliation per delivery at a time (2026-11-18): a
    # MANUAL snapshot taken while the worker is mid-way through recorded
    # analyst decisions would pin a half-processed delivery. Refused, not
    # queued and not waited for.
    async with disposition_followups.delivery_lock(intake_id) as slot:
        if not slot.acquired:
            raise HTTPException(409, disposition_followups.DELIVERY_BUSY_MESSAGE)
        result = await reconciliation.reconcile_delivery(db, intake_id)
        try:
            snapshot = await reconciliation.persist_snapshot(
                db, intake_id, result, job_id=job.id, actor=actor, trigger="MANUAL")
        except IntegrityError as exc:
            # Two concurrent persists computed the same max(sequence)+1; the
            # UNIQUE (job_id, sequence) constraint (uq_rce_snapshot_sequence)
            # made the slower one lose instead of letting duplicate sequences
            # exist. The other caller's snapshot IS the current state — refusing
            # with 409 is correct, retrying automatically is not (the operator
            # should read what was just pinned before pinning again).
            await db.rollback()
            raise HTTPException(
                409, "A concurrent reconciliation snapshot was persisted for this "
                     "delivery; read the current snapshot before persisting "
                     "again.") from exc

    # Read every response fact NOW, while the row is fresh from persist's own
    # commit+refresh: if the audit commit below fails, the session's ORM
    # state is expired and a later lazy attribute read would need implicit
    # async I/O against a dead transaction — the snapshot is durable, and the
    # response must be buildable without touching the session again.
    checks = list(snapshot.checks or [])
    snapshot_view = {
        "id": str(snapshot.id), "sequence": snapshot.sequence,
        "trigger": snapshot.trigger, "created_at": snapshot.created_at,
        "hash": snapshot.hash, "passed": bool(snapshot.passed),
        "failure_reason": snapshot.failure_reason,
    }
    try:
        from app.tefca_registry import audit as reg_audit

        actor_id, actor_email = reg_audit.actor_of(user)
        reg_audit.record(
            db, "rce_reconciliation_snapshot_manual", actor_id=actor_id,
            actor_email=actor_email, ip_address=_client_ip(request),
            metadata={"intake_id": str(intake_id), "job_id": str(job.id),
                      "snapshot_id": snapshot_view["id"],
                      "sequence": snapshot_view["sequence"],
                      "passed": snapshot_view["passed"],
                      "reason": body.reason.strip()})
        await db.commit()
    except Exception as exc:  # noqa: BLE001 — the snapshot is already durable;
        # a failed audit write is reported at ERROR (the audit-availability
        # bar) and never hides the snapshot. No rollback here: every response
        # value was read into `snapshot_view` BEFORE this block, so nothing
        # below touches the session, and the request-scoped session is torn
        # down by `get_db` — the same log-only posture `_audit_deprecated_use`
        # already uses for an audit-write failure.
        logger.error("manual snapshot audit row failed: %s", type(exc).__name__)

    return {
        "intake_id": str(intake_id),
        "snapshot": snapshot_view,
        "checks_total": len(checks),
        "failed_checks": [c for c in checks if not c.get("passed")],
        "note": ("Persisted append-only with trigger MANUAL; it is now the "
                 "latest snapshot and the one a NEW delivery-scoped report "
                 "will pin. Reports already generated keep the snapshot they "
                 "pinned. A failing check is persisted as failing — pinning "
                 "is not clearing."),
    }


# ── P0/P1 — profile and field map ────────────────────────────────────────────

@router.get("/field-map", summary="The locked 41-field RCE mapping")
async def field_map(user=Depends(require_role("viewer"))):
    from app.tefca_registry.rce import field_map as fm

    return {
        "version": fm.FIELD_MAP_VERSION,
        "profiled_file": fm.PROFILED_FILE,
        "profiled_sha256": fm.PROFILED_SHA256,
        "profiled_record_count": fm.PROFILED_RECORD_COUNT,
        "expected_schema_fingerprint": fm.EXPECTED_SCHEMA_FINGERPRINT,
        "field_count": fm.RCE_FIELD_COUNT,
        "fields": fm.mapping_table(),
        "empty_in_delivery": fm.empty_in_delivery(),
        "observed_vocabularies": {
            "sequoiaorgtype": list(fm.OBSERVED_SEQUOIA_ORG_TYPES),
            "organizationNodeType": list(fm.OBSERVED_ORG_NODE_TYPES),
            "hl7orgrole": list(fm.OBSERVED_HL7_ORG_ROLES),
            "purposesofuse_tokens": list(fm.OBSERVED_PURPOSE_TOKENS),
            "qhin_oids": list(fm.OBSERVED_QHIN_OIDS),
        },
        "note": ("OBSERVED facts, DOCUMENTED meaning and DOCUACTION "
                 "interpretation are carried separately on every field. A "
                 "column name is never treated as its definition."),
    }


# ── deprecation audit ────────────────────────────────────────────────────────

async def _audit_deprecated_use(db, user, request, filename) -> None:
    """One registry audit row per use of the deprecated synchronous upload.

    Never the delivered data: the actor, the address, the filename and the
    route it should have been. Never raises, never fails the upload.
    """
    try:
        from app.tefca_registry import audit as reg_audit

        actor_id, actor_email = reg_audit.actor_of(user)
        reg_audit.record(db, "rce_sync_upload_deprecated_used", actor_id=actor_id,
                         actor_email=actor_email, ip_address=_client_ip(request),
                         metadata={"original_filename": filename,
                                   "successor": OFFICIAL_DELIVERY_ROUTE,
                                   "sunset": SYNC_UPLOAD_SUNSET})
        await db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not audit deprecated sync upload use: %s", type(exc).__name__)


# ── Record comments (append-only, NON-DECISION) ──────────────────────────────
#
# Owner-selected storage model (2026-11-12): rce_record_comments. These routes
# store and read commentary anchored to an immutable source record. They are NOT
# a determination, resolution or approval path and never touch one: a comment
# closes no finding, accepts no supplemental NPI, changes no bucket, releases no
# hold and is not QA approval. Import is `qalead` (QA content that leaves the
# building, like the workbook export) with an audited 403; readback is `reviewer`
# (the floor for delivered values). Every operation is bound to the NAMED
# delivery. Until the 20261112_rce_record_comments migration is applied through the
# governed DEV release path, these answer 409 COMMENT_STORE_NOT_APPLIED.

COMMENT_IMPORT_ROLE = "qalead"
COMMENT_READ_ROLE = "reviewer"


class RecordCommentImportRequest(BaseModel):
    entries: List[Dict[str, Any]] = Field(
        description="Up to 500 comment entries. See record_comments._validate_entry.")
    batch_id: Optional[str] = Field(default=None, description="Optional UUID to resume a batch.")
    confirm: bool = Field(default=False, description="Must be true to write (apply only).")


def _audited_comment_role():
    from app.core.security import require_role_audited
    return require_role_audited(COMMENT_IMPORT_ROLE, resource_type="record_comments")


def _comment_actor(user) -> str:
    """The AUTHENTICATED importer, stored verbatim as `imported_by`. Never a placeholder:
    if neither an email nor a user id is available the call is refused."""
    who = (getattr(user, "email", None) or "").strip() or str(getattr(user, "id", None) or "").strip()
    if not who:
        raise HTTPException(409, "the authenticated importing actor could not be determined; "
                                 "nothing was written")
    return who


async def _comment_call(coro):
    from app.tefca_registry.rce import record_comments as rcm
    try:
        return await coro
    except rcm.CommentStoreNotApplied as exc:
        raise HTTPException(409, str(exc))
    except rcm.CommentRefused as exc:
        raise HTTPException(409, str(exc))


@router.post("/deliveries/{intake_id}/comments/preview",
             summary="Classify a batch of record comments without writing anything")
async def preview_record_comments(
    intake_id: str,
    body: RecordCommentImportRequest,
    db: AsyncSession = Depends(get_db),
    user=Depends(_audited_comment_role()),
):
    from app.tefca_registry import audit as reg_audit
    from app.tefca_registry.rce import record_comments as rcm

    actor = _comment_actor(user)
    result = await _comment_call(rcm.import_comments(
        db, intake_id=intake_id, entries=body.entries, actor=actor,
        batch_id=body.batch_id, dry_run=True))
    actor_id, actor_email = reg_audit.actor_of(user)
    reg_audit.record(db, "record_comments_previewed", None, actor_id=actor_id,
                     actor_email=actor_email,
                     metadata={"intake_id": intake_id, "batch_id": result["batch_id"],
                               "counts": result["counts"], "written": False})
    await db.commit()
    return result


@router.post("/deliveries/{intake_id}/comments/import",
             summary="Append a bounded, resumable batch of record comments")
async def import_record_comments(
    intake_id: str,
    body: RecordCommentImportRequest,
    db: AsyncSession = Depends(get_db),
    user=Depends(_audited_comment_role()),
):
    """Writes ONLY to rce_record_comments (plus one audit row of counts - never the
    text). Re-sending a batch is safe: duplicates report already_present."""
    from app.tefca_registry import audit as reg_audit
    from app.tefca_registry.rce import record_comments as rcm

    if not body.confirm:
        raise HTTPException(409, "confirm=true is required to write; preview first")
    actor = _comment_actor(user)
    result = await _comment_call(rcm.import_comments(
        db, intake_id=intake_id, entries=body.entries, actor=actor,
        batch_id=body.batch_id, dry_run=False))
    actor_id, actor_email = reg_audit.actor_of(user)
    reg_audit.record(db, "record_comments_imported", None, actor_id=actor_id,
                     actor_email=actor_email,
                     metadata={"intake_id": intake_id, "batch_id": result["batch_id"],
                               "counts": result["counts"], "written": True})
    await db.commit()
    return result


@router.get("/deliveries/{intake_id}/comments",
            summary="Read record comments back, verbatim, with provenance")
async def read_record_comments(
    intake_id: str,
    source_record_id: Optional[str] = Query(None),
    kind: Optional[str] = Query(None),
    current_only: bool = Query(True, description="False returns every version."),
    limit: int = Query(200, ge=1, le=500),
    after: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(COMMENT_READ_ROLE)),
):
    from app.tefca_registry.rce import record_comments as rcm
    return await _comment_call(rcm.list_comments(
        db, intake_id=intake_id, source_record_id=source_record_id, kind=kind,
        current_only=current_only, limit=limit, after=after))


# ── Supplemental NPI research (append-only, NON-DECISION) ────────────────────
#
# Persisted home for manual NPPES research on ONE delivered source record (migration
# 20261115_rce_npi_research). Not a correction, resolution, approval or bucket change; it fills no blank
# submitted NPI and removes no finding. Entry is `reviewer` (the analyst floor) and every call names the
# delivery AND the explicit source record (AGT_Record_ID) with its line/HCID/TEFCA id - no entity-only
# fallback. Until the migration is applied through the governed release path these answer 409
# SUPPLEMENTAL_RESEARCH_NOT_APPLIED.

NPI_RESEARCH_ENTRY_ROLE = "reviewer"
NPI_RESEARCH_READ_ROLE = "reviewer"


class SupplementalNpiResearchRequest(BaseModel):
    expected: Dict[str, Any] = Field(description="source_line, hcid and tefca_id of the record, checked against it.")
    action: str = Field(default="RECORD", description="RECORD | AMEND | WITHDRAW")
    researched_npi: Optional[str] = Field(default=None, description="10 digits, kept as text; never fills the original.")
    nppes_reference: Optional[str] = Field(default=None, description="What was looked up and where.")
    nppes_check_date: Optional[str] = Field(default=None, description="The ACTUAL research date, YYYY-MM-DD.")
    match_rationale: Optional[str] = Field(default=None, description="Why this NPPES record is this organization.")
    supersedes_id: Optional[str] = Field(default=None, description="Required for AMEND and WITHDRAW.")
    change_reason: Optional[str] = Field(default=None, description="Required for AMEND and WITHDRAW.")


async def _research_call(coro, db=None):
    from sqlalchemy.exc import IntegrityError
    from app.tefca_registry.rce import supplemental_research as sr
    try:
        return await coro
    except sr.ResearchStoreNotApplied as exc:
        raise HTTPException(409, str(exc))
    except sr.ResearchRefused as exc:
        raise HTTPException(409, str(exc))
    except IntegrityError as exc:
        # Two identical first entries can both pass the pre-checks; the loser fails at flush on the database's own
        # uniqueness. That is an expected conflict, not a server error: clear the failed transaction and say so.
        if "uq_rce_npi_research_" not in str(exc):
            raise
        if db is not None:
            await db.rollback()
        raise HTTPException(409, "an identical or conflicting research entry for this record was saved "
                                 "at the same moment; reload the record's research history and retry if needed")


@router.post("/deliveries/{intake_id}/records/{source_record_id}/supplemental-npi-research",
             summary="Enter manual NPPES research for one delivered record (append-only)")
async def enter_supplemental_npi_research(
    intake_id: str,
    source_record_id: str,
    body: SupplementalNpiResearchRequest,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(NPI_RESEARCH_ENTRY_ROLE)),
):
    from app.tefca_registry import audit as reg_audit
    from app.tefca_registry.rce import supplemental_research as sr

    actor = (getattr(user, "email", None) or "").strip()
    result = await _research_call(sr.record_entry(
        db, intake_id=intake_id, source_record_id=source_record_id, expected=body.expected,
        entry=body.model_dump(exclude={"expected"}), actor_email=actor,
        actor_user_id=getattr(user, "id", None), commit=False), db=db)
    actor_id, actor_email = reg_audit.actor_of(user)
    reg_audit.record(db, "supplemental_npi_research_entered", None, actor_id=actor_id, actor_email=actor_email,
                     metadata={"intake_id": intake_id, "source_record_id": source_record_id,
                               "action": body.action.upper(), "status": result["status"],
                               "entry_id": result["entry"]["id"]})
    await db.commit()
    return result


@router.get("/deliveries/{intake_id}/supplemental-npi-research",
            summary="Read supplemental NPI research back (current, or the full audit history)")
async def read_supplemental_npi_research(
    intake_id: str,
    source_record_id: Optional[str] = Query(None),
    current_only: bool = Query(True, description="False returns every entry, superseded and withdrawn included."),
    limit: int = Query(200, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_role(NPI_RESEARCH_READ_ROLE)),
):
    from app.tefca_registry.rce import supplemental_research as sr
    entries, truncated = await _research_call(sr.list_entries_page(
        db, intake_id=intake_id, source_record_id=source_record_id, current_only=current_only, limit=limit))
    # `truncated` is true when more rows matched than `limit` (at most 500): narrow with source_record_id or raise the
    # limit; a truncated list is never the whole history.
    return {"entries": entries, "truncated": truncated, "limit": limit}

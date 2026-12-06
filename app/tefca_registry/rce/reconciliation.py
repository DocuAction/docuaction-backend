"""
P12 — the hard reconciliation gate.

WHAT THIS PROVES
────────────────
    A  source records received          every delivered line
    B  rejected / held / excluded        not eligible to proceed, with a reason
    C  eligible                          A − B
    D  Area 2 curated records            must equal A: every line gets a row
    E  canonical registry promotions     must equal C
    F  verification population           reviews written, ⊆ E

    and, since 2026-09-17, the DISPOSITION EQUATION over persisted rows:

    Received = Created + Updated + Matched/Unchanged + Held + Rejected
             + Missing Key + Excluded

Every population is counted from the database, never estimated, and each
identity is asserted rather than described. A check that cannot be expressed as
an equality is not in here.

WHY EQUALITIES AND NOT TOLERANCES
A reconciliation that passes "within a few records" is not a reconciliation. If
23,566 lines arrive and 23,562 entities exist, the four missing ones must each
have a name and a reason — held, rejected, or unpromotable — and the arithmetic
must close exactly. Anything else means a record went somewhere nobody can
account for, which is the single failure this whole pipeline exists to prevent.

ORPHANS
Every Area 2 row must point at an Area 1 row that exists. Every registry
promotion must point back at an Area 2 row. Every correction must cite an issue
or carry a documented transformation reason. Every delivery report link must
point at a report and a snapshot that exist. Orphan counts are asserted at zero.

SNAPSHOTS
`persist_snapshot` writes the result of one reconciliation run to
`rce_reconciliation_snapshots` with a content hash, the build SHA and the
migration revision in force, so the verdict a report was generated from can be
re-read and re-verified later rather than recomputed from rows that may since
have moved on. The table's CHECK constraint refuses a `passed = true` snapshot
whose counts do not sum.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select, text

from app.core import request_context
from app.tefca_registry import models as reg
from app.tefca_registry.rce import dispositions as disp
from app.tefca_registry.rce import identifier_decisions
from app.tefca_registry.rce import models as m
from app.tefca_registry.rce import run_selection
from app.tefca_registry.rce import traceability_models as tm

logger = logging.getLogger(__name__)


class ReconciliationFailure(RuntimeError):
    """A population did not reconcile. Never downgraded to a warning."""


async def _scalar(db, stmt) -> int:
    return int((await db.execute(stmt)).scalar() or 0)


#: Analyst WORK ITEMS are questions, not determinations (see the comment where
#: `reconcile_delivery` uses this). One spelling, shared by every review check.
_NOT_WORK_ITEM = (
    "  AND COALESCE(r.verification_results->>'queue_source', '') NOT IN "
    "      ('RCE_DQ_HUMAN_REQUIRED', 'RCE_POST_PROMOTION_VERIFICATION') ")

#: The three review statements below are assembled HERE, at import time, from
#: string literals only (`"".join` of constants; no f-string, no `+`, no runtime
#: value). Every value a caller supplies is a bound parameter. `_NOT_WORK_ITEM`
#: stays the single spelling they share.
_DEFAULT_ROUTED_UNADJUDICATED_SQL = "".join((
    "SELECT count(*) FROM review_records r "
    "WHERE r.entity_id IN (SELECT canonical_entity_id FROM rce_curated_records "
    "                      WHERE source_intake_id = CAST(:i AS uuid) "
    "                        AND canonical_entity_id IS NOT NULL) ",
    _NOT_WORK_ITEM,
    "  AND r.classification_rule = :dc "
    "  AND r.reviewer_resolution IS NULL "
    "  AND NOT EXISTS ("
    "      SELECT 1 FROM review_decision_events e "
    "      WHERE e.review_id = r.review_id "
    "        AND e.event_type IN (:det, :sup) "
    "        AND NOT EXISTS (SELECT 1 FROM review_decision_events s "
    "                        WHERE s.supersedes_decision_id = e.id))"))

#: Statuses that state an actual answer from a reached source: VERIFIED, NOT_FOUND
#: ("reached, no record") and the OIG LEIE `excluded` literal. `not_checked`,
#: `unavailable` and `failed` are deliberately absent, so a row never qualifies
#: merely for existing. The full reasoning is in the comment above the
#: `reviews_without_evidence` check in `reconcile_delivery`; change both together.
_QUALIFYING_VERIFICATION_STATUSES = "('verified', 'not_found', 'excluded')"

_REVIEWS_WITHOUT_EVIDENCE_SQL = "".join((
    "SELECT count(*) FROM review_records r "
    "WHERE r.entity_id IN (SELECT canonical_entity_id FROM rce_curated_records "
    "                      WHERE source_intake_id = CAST(:i AS uuid) "
    "                        AND canonical_entity_id IS NOT NULL) ",
    _NOT_WORK_ITEM,
    "  AND (r.verification_results IS NULL "
    "       OR r.verification_results->'dimensions' IS NULL "
    "       OR jsonb_array_length(r.verification_results->'dimensions') = 0)"
    "  AND NOT EXISTS (SELECT 1 FROM tefca_verifications v "
    "                  WHERE v.review_id = r.review_id "
    "                   AND v.verification_status IN ",
    _QUALIFYING_VERIFICATION_STATUSES, ")"))

_REVIEWS_WITHOUT_RULE_SQL = "".join((
    "SELECT count(*) FROM review_records r "
    "WHERE r.entity_id IN (SELECT canonical_entity_id FROM rce_curated_records "
    "                      WHERE source_intake_id = CAST(:i AS uuid) "
    "                        AND canonical_entity_id IS NOT NULL) ",
    _NOT_WORK_ITEM,
    "  AND r.classification_bucket IS NOT NULL "
    "  AND r.classification_rule IS NULL"))

#: The name of the one check that reads analyst-adjudication state.
ADJUDICATION_CHECK = "Every default-routed determination is adjudicated"


def _adjudication_detail(count: int) -> str:
    from app.tefca_registry.rce.arc_pipeline import UNMATCHED_RULE_CODE

    return (f"{count} default-routed ({UNMATCHED_RULE_CODE}) review(s) await an "
            f"analyst resolution")


async def default_routed_unadjudicated(db, intake_id) -> int:
    """Default-routed reviews of this delivery's promoted entities that no
    analyst has adjudicated. The statement `reconcile_delivery` has run for
    its adjudication check since 2026-10-31, moved here unchanged.

    SCOPE, as written: every review of an entity this delivery promoted to -
    whichever delivery, sample or route the review was made for.
    """
    from app.tefca_registry.rce.arc_pipeline import UNMATCHED_RULE_CODE

    return await _scalar(db, text(_DEFAULT_ROUTED_UNADJUDICATED_SQL).bindparams(
            i=intake_id, dc=UNMATCHED_RULE_CODE,
            det=reg.ReviewDecisionEvent.ANALYST_DETERMINATION,
            sup=reg.ReviewDecisionEvent.SUPERSEDING_DETERMINATION))


def _promoted_entity_ids(intake_id):
    return select(m.RceCuratedRecord.canonical_entity_id).where(
        m.RceCuratedRecord.source_intake_id == intake_id,
        m.RceCuratedRecord.canonical_entity_id.isnot(None))


async def _reviews_of_promoted(db, intake_id) -> int:
    """F: reviews written over this delivery's promoted entities."""
    return await _scalar(db, select(func.count()).select_from(reg.ReviewRecord)
                         .where(reg.ReviewRecord.entity_id.in_(_promoted_entity_ids(intake_id))))


async def reconcile_delivery(db, intake_id) -> Dict[str, Any]:
    """Full A–F reconciliation for one delivery, plus the disposition equation."""
    intake = await db.get(m.RceSourceIntake, intake_id)
    if intake is None:
        raise ValueError(f"No intake {intake_id}")

    # ── A — everything that arrived ──
    a_received = await _scalar(db, select(func.count()).select_from(m.RceSourceRecord)
                               .where(m.RceSourceRecord.source_intake_id == intake_id))
    a_declared = intake.record_count

    # ── D — Area 2 ──
    d_curated = await _scalar(db, select(func.count()).select_from(m.RceCuratedRecord)
                              .where(m.RceCuratedRecord.source_intake_id == intake_id))
    status_counts = {status: int(count) for status, count in (await db.execute(
        select(m.RceCuratedRecord.record_status, func.count())
        .where(m.RceCuratedRecord.source_intake_id == intake_id)
        .group_by(m.RceCuratedRecord.record_status))).all()}

    # ── dispositions — the persisted accounting ──
    disposition_counts = await disp.counts_for_intake(db, intake_id)
    without_disposition = await disp.records_without_disposition(db, intake_id)
    equation = disp.equation(disposition_counts, a_received)

    # ── B — not eligible to proceed ──
    b_held = status_counts.get("HELD", 0)
    b_rejected = status_counts.get("REJECTED", 0)
    # Rows the pipeline accounted as EXCLUDED or MISSING_KEY are neither held
    # nor rejected in Area 2 status terms, yet they are legitimately not
    # promoted. They belong to B, or E == C would report them as lost.
    b_excluded = await _scalar(db, text("""
        SELECT count(*) FROM rce_curated_records c
        JOIN rce_current_dispositions d ON d.source_record_id = c.source_record_id
        WHERE c.source_intake_id = CAST(:i AS uuid)
          AND c.canonical_entity_id IS NULL
          AND c.record_status NOT IN ('HELD', 'REJECTED')
          AND d.disposition IN ('EXCLUDED', 'MISSING_KEY')""").bindparams(i=intake_id))
    b_total = b_held + b_rejected + b_excluded
    c_eligible = a_received - b_total

    # ── E — canonical registry ──
    e_promoted = await _scalar(db, select(func.count()).select_from(m.RceCuratedRecord)
                               .where(m.RceCuratedRecord.source_intake_id == intake_id,
                                      m.RceCuratedRecord.canonical_entity_id.isnot(None)))
    e_source_marked = await _scalar(
        db, select(func.count()).select_from(m.RceSourceRecord)
        .where(m.RceSourceRecord.source_intake_id == intake_id,
               m.RceSourceRecord.promotion_status == "promoted"))
    e_entities = await _scalar(
        db, select(func.count(func.distinct(m.RceCuratedRecord.canonical_entity_id)))
        .where(m.RceCuratedRecord.source_intake_id == intake_id,
               m.RceCuratedRecord.canonical_entity_id.isnot(None)))

    # ── F — verification population ──
    promoted_ids = _promoted_entity_ids(intake_id)
    f_reviews = await _reviews_of_promoted(db, intake_id)
    f_entities = await _scalar(
        db, select(func.count(func.distinct(reg.ReviewRecord.entity_id)))
        .where(reg.ReviewRecord.entity_id.in_(promoted_ids)))

    # ── orphans ──
    orphan_curated = await _scalar(db, text(
        "SELECT count(*) FROM rce_curated_records c "
        "LEFT JOIN rce_source_records s ON s.id = c.source_record_id "
        "WHERE c.source_intake_id = CAST(:i AS uuid) AND s.id IS NULL").bindparams(i=intake_id))
    orphan_promotion = await _scalar(db, text(
        "SELECT count(*) FROM rce_curated_records c "
        "LEFT JOIN tefca_reg_entities e ON e.id = c.canonical_entity_id "
        "WHERE c.source_intake_id = CAST(:i AS uuid) AND c.canonical_entity_id IS NOT NULL "
        "AND e.id IS NULL").bindparams(i=intake_id))
    orphan_issue = await _scalar(db, text(
        "SELECT count(*) FROM rce_issues i "
        "LEFT JOIN rce_source_records s ON s.id = i.source_record_id "
        "WHERE i.source_intake_id = CAST(:i AS uuid) AND i.source_record_id IS NOT NULL "
        "AND s.id IS NULL").bindparams(i=intake_id))
    orphan_correction = await _scalar(db, text(
        "SELECT count(*) FROM rce_correction_details d "
        "LEFT JOIN rce_curated_records c ON c.id = d.curated_record_id "
        "WHERE c.id IS NULL"))
    corrections_total = await _scalar(db, text(
        "SELECT count(*) FROM rce_correction_details d "
        "JOIN rce_curated_records c ON c.id = d.curated_record_id "
        "WHERE c.source_intake_id = CAST(:i AS uuid)").bindparams(i=intake_id))
    # A correction must cite an issue OR carry a documented reason. Both empty
    # would be an unexplained edit to delivered data.
    corrections_unexplained = await _scalar(db, text(
        "SELECT count(*) FROM rce_correction_details d "
        "JOIN rce_curated_records c ON c.id = d.curated_record_id "
        "WHERE c.source_intake_id = CAST(:i AS uuid) AND d.issue_id IS NULL "
        "AND (d.correction_reason IS NULL OR d.correction_reason = '')"
    ).bindparams(i=intake_id))
    # Delivery report links: the report and the snapshot each link names must
    # exist. `report_id` is the `review_reports.report_id` string; the snapshot
    # is a declared FK, so a missing one can only mean the row was never there.
    orphan_report_links = await _scalar(db, text(
        "SELECT count(*) FROM rce_delivery_report_links l "
        "LEFT JOIN review_reports r ON r.report_id = l.report_id "
        "LEFT JOIN rce_reconciliation_snapshots s ON s.id = l.snapshot_id "
        "WHERE l.intake_id = CAST(:i AS uuid) AND (r.report_id IS NULL OR s.id IS NULL)"
    ).bindparams(i=intake_id))
    report_links_total = await _scalar(db, text(
        "SELECT count(*) FROM rce_delivery_report_links "
        "WHERE intake_id = CAST(:i AS uuid)").bindparams(i=intake_id))

    # ── identifier conflicts ──
    unresolved_conflicts = await identifier_decisions.unresolved_for_intake(db, intake_id)
    # Every record whose latest identifier decision is still CONFLICT_RAISED
    # must be HELD (or REJECTED) in Area 2. A released record with an open
    # conflict would have reached the registry past an undecided question.
    conflicts_not_held = await _scalar(db, text("""
        SELECT count(*) FROM (
          SELECT DISTINCT ON (entity_id, identifier_type) decision, source_record_id
          FROM tefca_identifier_decision_events
          WHERE intake_id = CAST(:i AS uuid)
          ORDER BY entity_id, identifier_type, sequence DESC) x
        JOIN rce_curated_records c ON c.source_record_id = x.source_record_id
        WHERE x.decision = 'CONFLICT_RAISED'
          AND (c.record_status <> 'HELD' OR c.canonical_entity_id IS NOT NULL)
    """).bindparams(i=intake_id))

    # ── rule execution coverage ──
    runs = (await db.execute(
        select(m.RceIngestionRun).where(
            m.RceIngestionRun.source_intake_id == intake_id)
        .order_by(m.RceIngestionRun.started_at.desc()))).scalars().all()
    latest_run = runs[0] if runs else None
    rule_rows = []
    if latest_run is not None:
        rule_rows = (await db.execute(
            select(m.RceRuleExecutionHistory).where(
                m.RceRuleExecutionHistory.run_id == latest_run.id)
            .order_by(m.RceRuleExecutionHistory.rule_id))).scalars().all()
    rules_under_evaluated = [
        r.rule_id for r in rule_rows if (r.records_evaluated or 0) != a_received]
    rules_failed = [r.rule_id for r in rule_rows if r.execution_status != "COMPLETE"]

    # ── findings, current run ──
    findings_by_severity = {sev: int(n) for sev, n in (await db.execute(
        select(m.RceIssue.severity, func.count())
        .where(run_selection.issues_filter(intake_id))
        .group_by(m.RceIssue.severity))).all()}
    findings_open_high = await _scalar(
        db, select(func.count()).select_from(m.RceIssue)
        .where(run_selection.issues_filter(intake_id),
               m.RceIssue.severity.in_(("CRITICAL", "HIGH")),
               m.RceIssue.resolution.in_(("OPEN", "PROPOSED", "UNDER_REVIEW"))))
    warnings = sum(findings_by_severity.get(s, 0) for s in ("LOW", "INFORMATIONAL"))

    # ── relationships ──
    relationship_edges = await _scalar(
        db, select(func.count()).select_from(reg.TefcaEntityRelationship)
        .where(reg.TefcaEntityRelationship.child_entity_id.in_(promoted_ids)))

    # ── determinations trace to evidence ──
    # Analyst WORK ITEMS opened by the two bridges (queue_source
    # RCE_DQ_HUMAN_REQUIRED / RCE_POST_PROMOTION_VERIFICATION) are questions,
    # not determinations: classification_bucket, reviewer_resolution and
    # reportable_at are NULL by design and no dimension evidence is ever
    # attached to them (that belongs to verify_and_classify's sampled
    # reviews). They must not read as "a determination without evidence" -
    # which would flip the delivery's verdict for one entity's open question
    # (pre-merge review Decision 2 follow-up, 2026-09-16).
    # (`_NOT_WORK_ITEM`, composed into the three review statements at module level.)
    # A SECOND, OLDER evidence shape exists alongside the sampled reviews'
    # `dimensions` array: the single-entity Priority Review / ad-hoc Verify
    # action (`review_service.run_review`, still reachable from
    # POST /priority-review and the entity detail page) writes
    # verification_results as {fields, sources, address_match,
    # confidence_score, entity_resolution} - a real, per-source evidence
    # model that has never carried a `dimensions` key, because it predates
    # that array and was never migrated onto it. Both shapes write one
    # `tefca_verifications` row per source probed (unconditionally, in the
    # same transaction as the ReviewRecord), so that table is the one
    # evidence signal common to every review-creation path, regardless of
    # which one wrote the row.
    #
    # NOT EVERY ROW IN THAT TABLE IS EVIDENCE, THOUGH. `TefcaVerification`'s
    # own docstring names the authoritative five-state taxonomy -
    # VERIFIED, NOT_FOUND, NOT_CHECKED, UNAVAILABLE, FAILED
    # (`bucket_classifier.VERIFICATION_STATES`) - and is explicit that
    # `unavailable` (a third party's outage) "must never count against an
    # entity", exactly like `not_checked` (a disclosed non-attempt: no
    # connector, no NPI, not applicable - `review_service.NO_CONNECTOR`) and
    # `failed` (an uncaught exception probing the source: a bug in this
    # code, not a fact about the entity). Only a row stating an actual
    # answer from a reached source is substantive: VERIFIED, NOT_FOUND
    # ("reached, no record" - the docstring says this "must" count), and the
    # OIG LEIE-specific `excluded` literal (an active exclusion hit; the
    # single most significant negative finding the model has, driving B4 -
    # see `bucket_classifier.py`'s own rule conditions). `clear` (LEIE's
    # positive counterpart) is never itself persisted here: `run_review`
    # rewrites it to `verified` before the row is written, so it needs no
    # entry of its own. Accepting only these three keeps `not_checked` /
    # `unavailable` / `failed` - and anything not on this named list -
    # correctly non-qualifying by default, rather than accepting a row
    # merely for existing.
    # The list itself is `_QUALIFYING_VERIFICATION_STATUSES`, at module level.
    reviews_without_evidence = await _scalar(
        db, text(_REVIEWS_WITHOUT_EVIDENCE_SQL).bindparams(i=intake_id))
    reviews_without_rule = await _scalar(
        db, text(_REVIEWS_WITHOUT_RULE_SQL).bindparams(i=intake_id))
    # Default-routed determinations are the complement of the rule-citation
    # check above, not an exemption from it. When no active rule matches, every
    # classification writer records the documented reserved code
    # (`arc_pipeline.UNMATCHED_RULE_CODE`) — honest provenance, but by its own
    # definition ("defaults to B3 for manual examination") the routing is a
    # question FOR a human, so it must not rest unexamined. Adjudication is
    # recognised through BOTH audited human paths (2026-10-31, CodeRabbit
    # review on PR #188): the direct confirm/reclassify route
    # (`review_routes.resolve_review`, which sets `reviewer_resolution`) and
    # the QA-gate event flow (`qa_gate.record_analyst_determination`, which
    # writes a ReviewDecisionEvent and deliberately leaves
    # `reviewer_resolution` NULL). The EXISTS below mirrors
    # `qa_gate._latest_determination`: a determination event counts only while
    # nothing supersedes it. Neither path is ever written by the system. A
    # blanket `reviewer_resolution IS NOT NULL` exemption on the rule-citation
    # check was considered and rejected (2026-10-30): it would have let a
    # resolved review with NO recorded provenance pass, which is the one thing
    # that check exists to catch.
    #
    # The statement itself lives in `default_routed_unadjudicated` (moved, not
    # changed, 2026-11-26) so the status attribution can ask the same question
    # with the same SQL instead of a copy that could drift.
    reviews_default_unadjudicated = await default_routed_unadjudicated(db, intake_id)

    checks: List[Dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str) -> None:
        checks.append({"check": name, "passed": bool(passed), "detail": detail})

    check("A: every delivered line stored",
          a_received == a_declared,
          f"{a_received} source records vs {a_declared} declared on the intake")
    check("D == A: every source record curated",
          d_curated == a_received,
          f"{d_curated} curated vs {a_received} source records")
    check("C = A − B: eligible population is exact",
          c_eligible == a_received - b_total,
          f"{c_eligible} eligible = {a_received} received − {b_total} "
          f"(held {b_held} + rejected {b_rejected} + excluded/missing key "
          f"{b_excluded})")
    check("E == C: every eligible record promoted",
          e_promoted == c_eligible,
          f"{e_promoted} promoted vs {c_eligible} eligible")
    check("E: Area 1 promotion markers agree with Area 2",
          e_source_marked == e_promoted,
          f"{e_source_marked} source records marked promoted vs "
          f"{e_promoted} curated records carrying an entity id")
    check("E: one registry entity per promoted record",
          e_entities == e_promoted,
          f"{e_entities} distinct entities vs {e_promoted} promoted records")
    check("F ⊆ E: every verification traces to a promoted entity",
          f_entities <= e_promoted,
          f"{f_reviews} reviews over {f_entities} entities, within "
          f"{e_promoted} promoted")
    check("Zero orphan Area 2 records", orphan_curated == 0,
          f"{orphan_curated} curated records with no Area 1 parent")
    check("Zero orphan promotions", orphan_promotion == 0,
          f"{orphan_promotion} curated records pointing at a missing entity")
    check("Zero orphan issues", orphan_issue == 0,
          f"{orphan_issue} issues pointing at a missing source record")
    check("Zero orphan corrections", orphan_correction == 0,
          f"{orphan_correction} corrections with no curated record")
    check("Every correction is explained", corrections_unexplained == 0,
          f"{corrections_unexplained} of {corrections_total} corrections cite "
          f"neither an issue nor a reason")
    check("Every rule evaluated every record", not rules_under_evaluated,
          f"{len(rules_under_evaluated)} rule(s) did not evaluate all "
          f"{a_received} records: {rules_under_evaluated[:5]}")
    check("No rule execution failed", not rules_failed,
          f"{len(rules_failed)} rule(s) failed: {rules_failed[:5]}")
    check("Every determination traces to evidence", reviews_without_evidence == 0,
          f"{reviews_without_evidence} review(s) carry no dimension evidence")
    check("Every determination cites a rule", reviews_without_rule == 0,
          f"{reviews_without_rule} classified review(s) carry no rule_code")
    check(ADJUDICATION_CHECK,
          reviews_default_unadjudicated == 0,
          _adjudication_detail(reviews_default_unadjudicated))
    # ── the 2026-09-17 additions ──
    check("Every source record has a current disposition",
          without_disposition == 0,
          f"{without_disposition} of {a_received} source records carry no "
          f"disposition event")
    check("Disposition equation: Received = Created + Updated + Matched/Unchanged "
          "+ Held + Rejected + Missing Key + Excluded",
          equation["holds"],
          f"{equation['received']} received vs {equation['accounted']} accounted "
          f"(difference {equation['difference']}): created {equation['created']}, "
          f"updated {equation['updated']}, unchanged "
          f"{equation['matched_unchanged']}, held {equation['held']}, rejected "
          f"{equation['rejected']}, missing key {equation['missing_key']}, "
          f"excluded {equation['excluded']}")
    check("Zero orphan report links", orphan_report_links == 0,
          f"{orphan_report_links} of {report_links_total} delivery report links "
          f"name a report or snapshot that does not exist")
    check("Unresolved identifier conflicts are all HELD", conflicts_not_held == 0,
          f"{unresolved_conflicts} unresolved conflict(s); {conflicts_not_held} "
          f"on record(s) that are not held")

    # ── 1.3.1: snapshot effects (delta / presence / stale marks / PENDING snapshot) ──
    # A delivery whose effects did not complete has a FAILED snapshot tip and
    # cannot pass: it never becomes READY_FOR_REVIEW, no review cycle or report
    # is created from it, and it cannot be approved. Deliveries processed
    # before the snapshot model (no MATCHING event carrying `snapshot`) are
    # legacy and pass this check unchanged.
    from app.tefca_registry.rce import snapshot_effects as se

    snap = await se.snapshot_state(db, intake_id)
    check("Snapshot effects completed (PENDING or APPROVED snapshot)",
          bool(snap.get("legacy")) or (snap.get("status") in (
              "PENDING", "APPROVED", "SUPERSEDED", "ROLLED_BACK")),
          ("legacy delivery: processed before the snapshot model" if snap.get("legacy")
           else f"snapshot tip status {snap.get('status')!r}"))

    # ── Area 1 integrity ──
    from app.tefca_registry.rce import repository as repo

    hashes = await repo.verify_record_hashes(db, intake_id)
    check("Area 1 raw lines still hash to their intake values", hashes["intact"],
          f"{hashes['mismatches']} mismatch(es) across "
          f"{hashes['records_checked']} records")
    stored_file = await repo.verify_stored_file(db, intake_id)
    if stored_file.get("checked"):
        check("Original delivery file unmodified", bool(stored_file.get("intact")),
              f"stored sha256 {'matches' if stored_file.get('intact') else 'DIFFERS'}")
    immutability = await repo.verify_immutable(db)

    passed = all(c["passed"] for c in checks)

    return {
        "intake_id": str(intake_id),
        "passed": passed,
        "populations": {
            "A_source_records_received": a_received,
            "B_rejected_or_held": b_total,
            "B_held": b_held,
            "B_rejected": b_rejected,
            "B_excluded_or_missing_key": b_excluded,
            "C_eligible": c_eligible,
            "D_curated_records": d_curated,
            "E_promoted_to_registry": e_promoted,
            "E_distinct_entities": e_entities,
            "F_verification_reviews": f_reviews,
            "F_verified_entities": f_entities,
        },
        "curated_status_counts": status_counts,
        "dispositions": disposition_counts,
        "equation": equation,
        "records_without_disposition": without_disposition,
        "identifier_conflicts": {"unresolved": unresolved_conflicts,
                                 "not_held": conflicts_not_held},
        "corrections": {"total": corrections_total,
                        "unexplained": corrections_unexplained},
        "report_links": {"total": report_links_total, "orphans": orphan_report_links},
        "rule_execution": {
            "run_id": str(latest_run.id) if latest_run else None,
            "rules_executed": len(rule_rows),
            "rules_under_evaluated": rules_under_evaluated,
            "rules_failed": rules_failed,
        },
        "dimensions": {
            "warnings": warnings,
            "findings": {"by_severity": findings_by_severity,
                         "open_high_or_critical": findings_open_high,
                         "total": sum(findings_by_severity.values())},
            "verification": {"reviews": f_reviews, "entities": f_entities,
                             "without_evidence": reviews_without_evidence,
                             "without_rule": reviews_without_rule,
                             "default_unadjudicated": reviews_default_unadjudicated},
            "relationships": {"edges": relationship_edges},
        },
        "area1_integrity": {"record_hashes": hashes, "stored_file": stored_file,
                            "immutability": immutability},
        "checks": checks,
        "failed_checks": [c for c in checks if not c["passed"]],
        "note": (
            "Every population is counted from the database. C = A − B and "
            "E = C are asserted as equalities, not tolerances: a record that "
            "does not appear on both sides of the arithmetic has gone somewhere "
            "nobody can account for. The disposition equation is proven over "
            "persisted, append-only events, not over this run's counters."
        ),
    }


# ── "may classification continue" is a different question from "passed" ──────
#
# PROPOSED 2026-11-26 - AN ADJUDICATION-POLICY CHANGE THAT NEEDS THE OWNER'S
# DECISION. Nothing below changes `reconcile_delivery`, its `checks`,
# `dimensions`, `equation` or `passed`, or what any snapshot stores: a delivery
# with an unadjudicated default-routed determination still does NOT pass, every
# snapshot of it still stores passed=false, and approval still refuses it.
#
# These helpers only READ a result (or a stored snapshot's `checks`) and answer
# one narrower question for the review-cycle gate and the status wording: is
# the adjudication check the ONLY thing that fails? If so the populations close
# and every determination traces to evidence and cites a rule - what is open is
# analyst work on determinations already made, which more classification
# neither needs nor disturbs.

#: What an open adjudication requirement keeps blocked, stated wherever the
#: requirement is reported.
ADJUDICATION_STILL_BLOCKS = (
    "approval of the delivery snapshot (final acceptance)",
    "a passing reconciliation: every reconciliation snapshot of this delivery "
    "stores passed=false until the determinations are adjudicated",
)

#: The scope of the count, in words (see `default_routed_unadjudicated`).
ADJUDICATION_SCOPE_NOTE = (
    "The count covers every default-routed review of an entity this delivery "
    "promoted to, including reviews made for an earlier delivery of the same "
    "organisation, by Priority Review or by shadow reassessment.")


def gate_view(checks) -> Dict[str, Any]:
    """Read `checks` (a live result's or a stored snapshot's) for the cycle
    gate and the status wording. Pure; reads only names and pass flags.

    `only_adjudication_open` is true when EXACTLY ONE check fails and it is
    `ADJUDICATION_CHECK`. No failed check at all, any other failed check - alone
    or beside it - or a malformed entry makes it false.
    """
    failed: List[Any] = []
    for c in checks or []:
        if not isinstance(c, dict) or not c.get("passed"):
            failed.append(c.get("check") if isinstance(c, dict) else None)
    return {
        "failed_checks": failed,
        "blocking_for_classification": [f for f in failed if f != ADJUDICATION_CHECK],
        "adjudication_open": ADJUDICATION_CHECK in failed,
        "only_adjudication_open": failed == [ADJUDICATION_CHECK],
    }


def open_adjudication_requirement(count: int) -> Dict[str, Any]:
    """The open requirement, as every surface reports it."""
    return {
        "requirement": ADJUDICATION_CHECK,
        "open": True,
        "count": int(count),
        "detail": _adjudication_detail(int(count)),
        "classification_may_continue": True,
        "approvable": False,
        "still_blocks": list(ADJUDICATION_STILL_BLOCKS),
        "scope": ADJUDICATION_SCOPE_NOTE,
        "label": f"Classification may continue - adjudication open ({int(count)})",
    }


# ── which evaluation does a status come from? ────────────────────────────────

SOURCE_LIVE = "live_evaluation"
SOURCE_SNAPSHOT = "persisted_snapshot"
SOURCE_NONE = "no_snapshot"

#: What `reconciliation.current` on the delivery detail has always meant. It
#: is NOT a comparison of the stored snapshot with a live evaluation.
CURRENT_FIELD_MEANING = (
    "`current` reports only whether recorded analyst finding-decisions have "
    "delivery processing (promotion and reconciliation) outstanding. It does "
    "not compare the stored snapshot with the reviews written since.")


async def status_attribution(db, intake_id, *, snapshot=None,
                             live_result: Optional[Dict[str, Any]] = None
                             ) -> Dict[str, Any]:
    """State WHICH evaluation a reconciliation status comes from (2026-11-26).

    The defect this answers: the delivery job stores its snapshot at the end
    of processing, BEFORE any review exists (verification is deferred to the
    review cycle), and nothing the cycle does writes another. A reader shown
    that snapshot's `passed: true` could not tell it from "passes now" - while
    the review-cycle gate, which evaluates live, was refusing the delivery.

    READ-ONLY and additive: it changes no check, no gate, no stored snapshot.

    For a status served from a stored snapshot it names the snapshot (id,
    sequence, trigger, time) and re-asks, live, the two questions whose
    answers move when reviews are written: how many reviews exist over the
    delivery's promoted entities, and how many default-routed ones are not
    adjudicated (the same statement the adjudication check runs). It does NOT
    run the full reconciliation (158 s measured on a 24,589-record delivery),
    so `passed_now` is:

        False  a check re-asked live fails now - whatever the snapshot says
        None   NOT ESTABLISHED: nothing re-asked fails, the rest was not re-run
        True   only for a full live evaluation (`live_result`)
    """
    from datetime import datetime, timezone

    evaluated_at = datetime.now(timezone.utc).isoformat()
    if live_result is not None:
        verification = (live_result.get("dimensions") or {}).get("verification") or {}
        failed = [c["check"] for c in live_result.get("failed_checks") or []]
        return {
            "status_source": SOURCE_LIVE, "evaluated_at": evaluated_at,
            "snapshot": None, "live_checks_evaluated": "all",
            "live_failed_checks": failed,
            "passed_now": bool(live_result.get("passed")),
            "reviews": {"at_snapshot": None, "now": verification.get("reviews")},
            "default_routed_unadjudicated": {
                "at_snapshot": None, "now": verification.get("default_unadjudicated")},
            "snapshot_predates_review_activity": None,
            "current_field_meaning": CURRENT_FIELD_MEANING,
            "statement": (
                f"Every check was evaluated live at {evaluated_at}; no stored "
                f"snapshot was used. Result: "
                f"{'passed' if live_result.get('passed') else 'NOT passed'}."),
        }

    reviews_now = await _reviews_of_promoted(db, intake_id)
    unadjudicated_now = await default_routed_unadjudicated(db, intake_id)
    live_failed = [ADJUDICATION_CHECK] if unadjudicated_now else []
    stored_reviews = stored_unadjudicated = None
    snapshot_view = None
    if snapshot is not None:
        verification = (snapshot.dimensions or {}).get("verification") or {}
        stored_reviews = verification.get("reviews")
        stored_unadjudicated = verification.get("default_unadjudicated")
        taken_at = snapshot.created_at.isoformat() if snapshot.created_at else None
        snapshot_view = {
            "id": str(snapshot.id), "sequence": snapshot.sequence,
            "trigger": snapshot.trigger, "created_at": taken_at,
            "passed": bool(snapshot.passed)}
    # Inferred from the COUNTS differing, not from timestamps.
    predates = None
    if snapshot is not None:
        predates = bool(
            (stored_reviews is not None and stored_reviews != reviews_now)
            or (stored_unadjudicated is not None and stored_unadjudicated != unadjudicated_now)
            or (stored_unadjudicated is None and unadjudicated_now > 0))

    if snapshot is None:
        statement = "No reconciliation snapshot is stored for this delivery."
    else:
        statement = (
            f"Stored snapshot {snapshot.sequence} ({snapshot.trigger}, taken "
            f"{taken_at}) recorded "
            f"{'a pass' if snapshot.passed else 'a failure'}.")
    if unadjudicated_now:
        statement += (
            f" Evaluated live at {evaluated_at}: {_adjudication_detail(unadjudicated_now)}, "
            f"so '{ADJUDICATION_CHECK}' does NOT pass now. The count covers every "
            f"review of an entity this delivery promoted to, whichever delivery the "
            f"review was made for - the scope the check itself uses.")
    else:
        statement += (
            f" Evaluated live at {evaluated_at}: no default-routed review awaits "
            f"adjudication. The other checks were not re-run; whether the delivery "
            f"passes now is not established by this read.")
    if predates:
        statement += (" The stored snapshot predates review activity "
                      f"(reviews then {stored_reviews}, now {reviews_now}).")
    return {
        "status_source": SOURCE_SNAPSHOT if snapshot is not None else SOURCE_NONE,
        "evaluated_at": evaluated_at,
        "snapshot": snapshot_view,
        "live_checks_evaluated": [ADJUDICATION_CHECK],
        "live_failed_checks": live_failed,
        "passed_now": False if live_failed else None,
        "reviews": {"at_snapshot": stored_reviews, "now": reviews_now},
        "default_routed_unadjudicated": {
            "at_snapshot": stored_unadjudicated, "now": unadjudicated_now},
        "snapshot_predates_review_activity": predates,
        "current_field_meaning": CURRENT_FIELD_MEANING,
        "statement": statement,
    }


async def assert_reconciled(db, intake_id) -> Dict[str, Any]:
    """Reconcile, and raise if it does not pass. The gate, as a call."""
    result = await reconcile_delivery(db, intake_id)
    if not result["passed"]:
        failures = "; ".join(f"{c['check']} — {c['detail']}"
                             for c in result["failed_checks"])
        raise ReconciliationFailure(
            f"Delivery {intake_id} did not reconcile: {failures}")
    return result


# ── snapshots ────────────────────────────────────────────────────────────────

def snapshot_hash(equation: Dict[str, Any], dimensions: Dict[str, Any],
                  checks: List[Dict[str, Any]]) -> str:
    """sha256 over the canonical JSON of what the snapshot asserts."""
    payload = json.dumps({"equation": equation, "dimensions": dimensions,
                          "checks": checks},
                         sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def migration_revision(db) -> str:
    """The Alembic revision the database is at, or 'unknown'."""
    try:
        value = (await db.execute(
            text("SELECT version_num FROM alembic_version LIMIT 1"))).scalar()
        return str(value)[:64] if value else "unknown"
    except Exception as exc:  # noqa: BLE001 — a missing table is reported, not fatal
        logger.warning("alembic_version not readable: %s", type(exc).__name__,
                       exc_info=True)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return "unknown"


async def _migration_revision_isolated() -> str:
    """`migration_revision`, on its own throwaway session.

    A delivery job (run 2026-09-17: job fb32f946, 7-record mixed-NPI
    delivery, DEV `docuaction_app` role - confirmed read-only, no grant
    lacks SELECT on alembic_version) never recovered from this probe
    failing on the pipeline's own long-lived session: the caught exception
    and its own `db.rollback()` still left that session's connection unable
    to complete the reconciliation stage's later work, and the job hung at
    RECONCILIATION with no further log output and no exception ever
    reaching the job's own error handling. This value is purely
    informational provenance on the snapshot - not worth risking the
    pipeline's transaction for - so it runs on an isolated session that can
    fail and be discarded without touching the caller's session at all.
    """
    from app.core.database import async_session_maker

    try:
        async with async_session_maker() as probe_db:
            return await migration_revision(probe_db)
    except Exception:  # noqa: BLE001 — informational only; never the pipeline's problem
        logger.warning("migration revision probe failed on its own session",
                       exc_info=True)
        return "unknown"


async def persist_snapshot(db, intake_id, result: Dict[str, Any], *, job_id,
                           actor: str, trigger: str,
                           reconstructed: bool = False,
                           extra_evidence: Optional[Dict[str, Any]] = None,
                           commit: bool = True
                           ) -> tm.RceReconciliationSnapshot:
    """Write one `RceReconciliationSnapshot` from a `reconcile_delivery` result.

    `sequence` is max+1 for the job. `source_evidence` records the population
    numbers and ids the verdict was computed from, so the snapshot can be
    re-verified against the rows later. Commits.

    `extra_evidence` adds caller facts to `source_evidence` (which is outside
    the snapshot hash): the deferred disposition worker records which accepted
    decisions one snapshot covers. It cannot replace a computed key.

    `commit=False` flushes instead of committing, so the caller can make the
    snapshot and its own bookkeeping ONE transaction (the deferred disposition
    worker: the snapshot and the completion of the decisions it covers are
    durable together or not at all). Every other caller commits here.
    """
    if job_id is None:
        raise ValueError("a reconciliation snapshot must belong to a delivery job")
    if trigger not in tm.SNAPSHOT_TRIGGERS:
        raise ValueError(f"unknown snapshot trigger {trigger!r}")

    equation = dict(result.get("equation") or {})
    dimensions = dict(result.get("dimensions") or {})
    checks = list(result.get("checks") or [])
    passed = bool(result.get("passed"))
    failed = [c for c in checks if not c.get("passed")]
    failure_reason = None
    if failed:
        failure_reason = "; ".join(
            f"{c['check']} — {c['detail']}" for c in failed)[:4000]

    sequence = int((await db.execute(
        select(func.max(tm.RceReconciliationSnapshot.sequence)).where(
            tm.RceReconciliationSnapshot.job_id == job_id))).scalar() or 0) + 1
    revision = await _migration_revision_isolated()

    snapshot = tm.RceReconciliationSnapshot(
        job_id=job_id, intake_id=intake_id, sequence=sequence,
        passed=passed, failure_reason=failure_reason,
        received=int(equation.get("received", 0)),
        created=int(equation.get("created", 0)),
        updated=int(equation.get("updated", 0)),
        matched_unchanged=int(equation.get("matched_unchanged", 0)),
        held=int(equation.get("held", 0)),
        rejected=int(equation.get("rejected", 0)),
        missing_key=int(equation.get("missing_key", 0)),
        excluded=int(equation.get("excluded", 0)),
        dimensions=dimensions, checks=checks,
        source_evidence={
            "intake_id": str(intake_id), "job_id": str(job_id),
            "populations": result.get("populations") or {},
            "curated_status_counts": result.get("curated_status_counts") or {},
            "dispositions": result.get("dispositions") or {},
            "records_without_disposition": result.get("records_without_disposition"),
            "identifier_conflicts": result.get("identifier_conflicts") or {},
            "rule_execution": result.get("rule_execution") or {},
            "report_links": result.get("report_links") or {},
            "corrections": result.get("corrections") or {},
            "area1_record_hashes": (result.get("area1_integrity") or {}).get(
                "record_hashes"),
            **{k: v for k, v in (extra_evidence or {}).items()
               if k in ("disposition_followups",)},
        },
        actor=(actor or "SYSTEM")[:320], trigger=trigger,
        hash=snapshot_hash(equation, dimensions, checks),
        build_sha=request_context.build_sha(),
        migration_revision=revision,
        correlation_id=request_context.correlation_id()[:64],
        reconstructed=bool(reconstructed),
    )
    db.add(snapshot)
    if not commit:
        await db.flush()
        await db.refresh(snapshot)
        return snapshot
    await db.commit()
    await db.refresh(snapshot)
    logger.info("reconciliation snapshot persisted",
                extra={"job_id": str(job_id), "sequence": sequence,
                       "passed": passed, "trigger": trigger})
    return snapshot


async def latest_snapshot(db, job_id) -> Optional[tm.RceReconciliationSnapshot]:
    """The highest-sequence snapshot for one job, or None."""
    if job_id is None:
        return None
    return (await db.execute(
        select(tm.RceReconciliationSnapshot)
        .where(tm.RceReconciliationSnapshot.job_id == job_id)
        .order_by(tm.RceReconciliationSnapshot.sequence.desc())
        .limit(1))).scalar_one_or_none()


async def snapshot_history_count(db, job_id) -> int:
    if job_id is None:
        return 0
    return await _scalar(db, select(func.count()).select_from(
        tm.RceReconciliationSnapshot).where(
        tm.RceReconciliationSnapshot.job_id == job_id))

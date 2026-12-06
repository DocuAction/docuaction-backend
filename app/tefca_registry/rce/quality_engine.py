"""
P3 + P4 + P5 — run the rule set over a delivery and write the Issue Ledger.

ONE PASS, EVERY RECORD, EVERY RULE
──────────────────────────────────
`records_evaluated` is recorded per rule, not per run, so the question "did all
records get evaluated?" has a per-rule answer. A rule that found nothing and a
rule that never executed produce identical issue counts — zero — and only the
execution history distinguishes them.

CROSS-RECORD FACTS ARE COMPUTED ONCE
Duplicate identifier maps and the set of known source ids are built in a single
pass before rule evaluation and handed to every rule through `RecordContext
.dataset`. Deriving them per record would be 23,566 × 23,566 comparisons; doing
it once is a single pass.

DETERMINISM
Same delivery + same rule config = same issues, in the same order, with the same
issue codes. Issue codes are assigned by (line number, rule id) ordering rather
than by insertion timing, so a re-run is diffable against the previous one.
"""

from __future__ import annotations

import collections
import json
import logging
import time
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select, text

from app.tefca_registry.rce import models as m
from app.tefca_registry.rce.field_map import (
    FIELD_MAP_VERSION,
    OBSERVED_QHIN_OIDS,
    RCE_FIELDS,
    empty_in_delivery,
)
from app.tefca_registry.rce import record_check_results as rcr
from app.tefca_registry.rce.quality_rules import (
    RULE_SET_VERSION,
    RULES,
    Finding,
    RecordContext,
    declaration_hash,
    rule_config_hash,
)

logger = logging.getLogger(__name__)

#: Records pulled from the database at a time. Sized so a 23,566-record delivery
#: never materialises entirely in memory as ORM objects.
BATCH_SIZE = 2000

#: Issues inserted per statement.
ISSUE_INSERT_BATCH = 2000


def issue_code(sequence: int, when: Optional[datetime] = None,
               run_ref: Optional[Any] = None) -> str:
    """DQ-YYYYMMDD-RRRRRRRR-NNNNNN, where RRRRRRRR identifies the RUN.

    THE DATE IS NOT A NAMESPACE
    ───────────────────────────
    `sequence` restarts at 1 on every run, so a code built from the date alone
    is only unique while at most one run happens per calendar day.
    `rce_issues.issue_code` is globally unique (`ix_rce_issues_issue_code`), so
    the SECOND legitimate run on a date — a second ONC delivery, or a re-run
    after a rule change — collides on its very first issue and is refused
    outright. Measured: delivery A wrote 17 issues, delivery B on the same date
    was refused with 0 rows persisted.

    That is not a hypothetical. `RceIngestionRun` exists precisely because a
    delivery "may be processed many times as rules improve", and September is
    the first month two deliveries could plausibly be processed on one day.

    THE RUN ID IS THE NAMESPACE, AND IT ALREADY EXISTS
    `run_ref` is the run's own UUID — already generated, already stored on every
    issue as `run_id`. Its first 8 hex characters discriminate concurrent and
    same-day runs without a counter, a MAX()+1 read, a retry loop or a sleep,
    none of which would be safe under concurrency. Two runs cannot share a
    prefix by construction, and the unique index remains the final boundary
    rather than something this format is trusted to replace.

    Determinism is preserved WITHIN a run: the sequence is still assigned by
    (line number, rule id) ordering, so two runs over the same delivery and rule
    set remain diffable position by position.

    `run_ref=None` keeps the historical two-part format. Nothing in the
    application relies on it — no foreign key references `issue_code`, and no
    code parses it — but the 36,916 delivered codes already written in that
    shape are never rewritten, and this keeps the old form expressible.
    """
    stamp = (when or datetime.now(timezone.utc)).strftime("%Y%m%d")
    if run_ref is None:
        return f"DQ-{stamp}-{sequence:06d}"
    ref = getattr(run_ref, "hex", None) or str(run_ref).replace("-", "")
    return f"DQ-{stamp}-{ref[:8]}-{sequence:06d}"


SNAPSHOT_DATE_KEY = "snapshot_date"


def snapshot_date_from_metadata(intake):
    """The delivery's population (snapshot) date, or None. Read only from
    `source_metadata[SNAPSHOT_DATE_KEY]` (ISO date), which an authorised operator records with
    a stated basis and an audit row. Never derived from received_at, created_at, the file name
    or the assessment date."""
    meta = getattr(intake, "source_metadata", None) or {}
    raw = meta.get(SNAPSHOT_DATE_KEY)
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def snapshot_date_is_audited(intake) -> bool:
    """True only when the snapshot date carries what the audited route writes with it
    (`snapshot_date.record_snapshot_date`: the stated basis and who recorded it). The
    FMT-003 version gate trusts a period only on that evidence; a bare key is not it."""
    from app.tefca_registry.rce import snapshot_date as sd
    meta = getattr(intake, "source_metadata", None) or {}
    return bool(str(meta.get(sd.BASIS_KEY) or "").strip()
                and str(meta.get(sd.RECORDED_BY_KEY) or "").strip())


def resolve_fmt_003_for_run(intake, assessment_date: date):
    """The FMT-003 version this run of this delivery uses (`quality_rules.
    resolve_fmt_003_version`), from the delivery's audited snapshot date and the run's
    assessment date. Reads nothing else and writes nothing."""
    from app.tefca_registry.rce.quality_rules import resolve_fmt_003_version
    return resolve_fmt_003_version(
        snapshot_date=snapshot_date_from_metadata(intake),
        assessment_date=assessment_date,
        snapshot_audited=snapshot_date_is_audited(intake))


async def _build_dataset_context(db, intake_id) -> Dict[str, Any]:
    """Cross-record facts, computed in one pass over the delivery."""
    rows = (await db.execute(
        select(m.RceSourceRecord.source_rce_id,
               m.RceSourceRecord.tefcaid,
               m.RceSourceRecord.hcid,
               m.RceSourceRecord.npi)
        .where(m.RceSourceRecord.source_intake_id == intake_id))).all()

    known_ids = set()
    source_id_counts: collections.Counter = collections.Counter()
    tefcaid_counts: collections.Counter = collections.Counter()
    hcid_counts: collections.Counter = collections.Counter()
    npi_counts: collections.Counter = collections.Counter()
    for source_id, tefcaid, hcid, npi in rows:
        if source_id:
            known_ids.add(source_id)
            source_id_counts[source_id] += 1
        if tefcaid:
            tefcaid_counts[tefcaid] += 1
        if hcid:
            hcid_counts[hcid] += 1
        if npi:
            npi_counts[npi] += 1

    # 1.3.0 — the delivery is not the whole namespace. A parent or a
    # delegated authority may be an entity an EARLIER delivery promoted, and
    # "new entrant" is only meaningful against the previous delivery.
    # 1.8.0 — "previous" must be a COMPARABLE delivery, not merely the latest
    # earlier intake: a smoke-test or synthetic intake between two directory
    # snapshots is not the population these ids could have been present in,
    # and using it flags continuing records as history-less new entrants.
    from app.tefca_registry import models as reg
    from app.tefca_registry.rce.delivery_delta import comparable_previous_delivery

    registry_oids = {v for (v,) in (await db.execute(
        select(reg.TefcaEntityIdentifier.identifier_value)
        .where(reg.TefcaEntityIdentifier.identifier_type == "rce_org_oid"))).all()}
    previous_ids: set = set()
    previous = None
    intake = await db.get(m.RceSourceIntake, intake_id)
    if intake is not None:
        previous = await comparable_previous_delivery(db, intake)
    if previous is not None:
        previous_ids = {v for (v,) in (await db.execute(
            select(m.RceSourceRecord.source_rce_id)
            .where(m.RceSourceRecord.source_intake_id == previous.id,
                   m.RceSourceRecord.source_rce_id.isnot(None)))).all()}
    new_entrant_ids = (known_ids - previous_ids - registry_oids) if previous is not None else set()

    return {
        "expected_field_count": len(RCE_FIELDS),
        "known_source_ids": known_ids,
        "qhin_oids": set(OBSERVED_QHIN_OIDS),
        "registry_oids": registry_oids,
        "previous_intake_id": str(previous.id) if previous is not None else None,
        "previous_source_ids": previous_ids,
        "new_entrant_ids": new_entrant_ids,
        "source_id_duplicates": {v: n for v, n in source_id_counts.items() if n > 1},
        "tefcaid_duplicates": {v: n for v, n in tefcaid_counts.items() if n > 1},
        "hcid_duplicates": {v: n for v, n in hcid_counts.items() if n > 1},
        "npi_duplicates": {v: n for v, n in npi_counts.items() if n > 1},
    }


async def _registry_watermark(db) -> str:
    """A cheap, stable stamp of the registry OID namespace INT-002 reads:
    identifier row count | active count | newest created_at. It does not see an
    in-place edit that adds no row and changes no status."""
    from app.tefca_registry import models as reg

    row = (await db.execute(
        select(func.count(), func.count().filter(
                   reg.TefcaEntityIdentifier.identifier_status == "active"),
               func.max(reg.TefcaEntityIdentifier.created_at))
        .where(reg.TefcaEntityIdentifier.identifier_type == "rce_org_oid"))).one()
    newest = row[2].isoformat() if row[2] is not None else "none"
    return f"{row[0]}|{row[1]}|{newest}"


def _dataset_level_findings(intake) -> List[Finding]:
    """Findings about the DELIVERY rather than about any one record.

    Empty columns are reported once here. Reporting them per record would write
    23,566 identical issues for each of the six columns the delivery leaves
    blank — 141,396 rows that say one thing — and would bury every finding that
    is actually about a record.
    """
    findings: List[Finding] = []
    headers = list(intake.headers or [])
    always_empty = empty_in_delivery()
    delivered_empty = [c for c in always_empty if c in headers]
    if delivered_empty:
        findings.append(Finding(
            "SCH-002", "COLUMN_EMPTY_IN_DELIVERY", "INFORMATIONAL",
            f"{len(delivered_empty)} columns are present in the header but "
            f"empty on every record: {', '.join(delivered_empty)}. Structurally "
            f"delivered, semantically absent. Recorded once for the delivery "
            f"rather than once per record.",
            "NO_CORRECTION", field_name=", ".join(delivered_empty)))
    metadata = intake.source_metadata or {}
    if metadata.get("schema_drift"):
        findings.append(Finding(
            "SCH-003", "SCHEMA_DRIFT", "CRITICAL",
            "The delivered header does not match the locked 41-field map. "
            "Records are preserved, but promotion is held: parsing an unknown "
            "schema against a stale map would mis-assign values.",
            "QA_REQUIRED", field_name="__header__"))
    if metadata.get("mojibake_cells"):
        findings.append(Finding(
            "SCH-004", "ENCODING_ANOMALY", "MEDIUM",
            f"{metadata['mojibake_cells']} cells carry UTF-8-through-CP1252 "
            f"corruption markers. Values are preserved exactly as delivered; "
            f"nothing is re-decoded, because a guessed re-decode would put a "
            f"value in the record that the RCE never sent.",
            "HUMAN_REQUIRED", field_name="__encoding__"))
    return findings


#: D-12 PROPOSED, INACTIVE by default: pin the assessment-as-of date for a
#: quality run so re-assessing identical pinned inputs is reproducible by
#: construction. May only be set under the recorded D-12 decision. Unset,
#: unparseable or in the future → ignored with an error log, behavior unchanged.
PROPOSED_ASSESSMENT_AS_OF_ENV = "RCE_PROPOSED_ASSESSMENT_AS_OF"


def _proposed_assessment_as_of() -> Optional[date]:
    """D-12 assessment date from the env flag: a past-or-today ISO date (UTC),
    else None with an error log and unchanged behavior."""
    import os
    raw = (os.getenv(PROPOSED_ASSESSMENT_AS_OF_ENV) or "").strip()
    if not raw:
        return None
    try:
        value = date.fromisoformat(raw)
    except ValueError:
        logger.error("%s=%r is not an ISO date; assessment date stays the run "
                     "start", PROPOSED_ASSESSMENT_AS_OF_ENV, raw)
        return None
    # UTC, deliberately: the run rows and gates are UTC-based, and a
    # server-local date could accept tomorrow's UTC date near midnight.
    if value > datetime.now(timezone.utc).date():
        logger.error("%s=%s is in the future; a run cannot be assessed as of a "
                     "date that has not happened. Assessment date stays the run "
                     "start", PROPOSED_ASSESSMENT_AS_OF_ENV, value.isoformat())
        return None
    return value


async def run_quality_engine(
    db,
    intake_id,
    *,
    executed_by: str = "SYSTEM",
    assessment_as_of: Optional[date] = None,
) -> Dict[str, Any]:
    """Evaluate every rule against every record of a delivery.

    Returns the run summary. Issues are written to `rce_issues`; per-rule
    execution is written to `rce_rule_execution_history`.
    """
    intake = await db.get(m.RceSourceIntake, intake_id)
    if intake is None:
        raise ValueError(f"No intake {intake_id}")

    # ── effective-dated rule variants (FMT-003 1.1.0: PROPOSED, INERT) ──
    # WHILE NO EFFECTIVE DATE IS SET (the shipped state) this block does
    # nothing: `variant` stays None, `rule_versions` stays empty, and every
    # statement below runs in the order main runs it, with main's values.
    #
    # ONCE A DATE IS SET the version is resolved here, before the run row
    # exists, because `rule_config_hash` is written at INSERT and is not
    # updatable afterwards (20260830_run_lifecycle_grant). Resolving it needs
    # the assessment date, so in that state only, the future-date refusal and
    # the D-12 env read happen here instead of after the dataset is built.
    # The run's hash, its per-rule history, every issue it writes and the
    # summary it returns then carry the one resolved value. Validation is here
    # and not in the rule: a rule that raised per record would be swallowed
    # below and the delivery would lose its findings.
    from app.tefca_registry.rce.quality_rules import (
        FMT_003_V1_1_EFFECTIVE, RULE_VERSIONS_KEY, run_rule_versions,
        validate_rule_versions)
    rule_versions: Dict[str, str] = {}
    variant = None
    if FMT_003_V1_1_EFFECTIVE is not None:
        if (assessment_as_of is not None
                and assessment_as_of > datetime.now(timezone.utc).date()):
            raise ValueError(
                f"assessment_as_of={assessment_as_of.isoformat()} is in the future; "
                f"a run cannot be assessed as of a date that has not happened.")
        variant = {"started_at": datetime.utcnow(),
                   "pinned": assessment_as_of or _proposed_assessment_as_of()}
        variant["fmt_003"] = resolve_fmt_003_for_run(
            intake, variant["pinned"] or variant["started_at"].date())
        rule_versions = run_rule_versions(variant["fmt_003"])
        validate_rule_versions(rule_versions)

    config_hash = rule_config_hash(rule_versions)
    run = m.RceIngestionRun(
        source_intake_id=intake.id,
        rule_set_version=RULE_SET_VERSION,
        rule_config_hash=config_hash,
        field_map_version=FIELD_MAP_VERSION,
        started_at=variant["started_at"] if variant else datetime.utcnow(),
        run_status="RUNNING",
        executed_by=executed_by,
    )
    db.add(run)
    await db.flush()

    dataset = await _build_dataset_context(db, intake.id)
    # Effective-dated rules (BR-NPI-TRTMNT-001) read the run's own date, so a
    # re-run of an old delivery is assessed as of today and says so — UNLESS a
    # pinned assessment-as-of date was supplied (D-12 proposal; explicit
    # parameter wins over the env override, both inactive by default). An
    # explicit future date is a caller error and is refused rather than logged
    # away; the env path validates and logs inside its own reader.
    if (assessment_as_of is not None
            and assessment_as_of > datetime.now(timezone.utc).date()):
        raise ValueError(
            f"assessment_as_of={assessment_as_of.isoformat()} is in the future; "
            f"a run cannot be assessed as of a date that has not happened.")
    if variant:
        pinned = variant["pinned"]      # read once, above; never read twice
    else:
        pinned = assessment_as_of or _proposed_assessment_as_of()
    dataset["assessment_date"] = pinned or run.started_at.date()
    if rule_versions:
        dataset[RULE_VERSIONS_KEY] = dict(rule_versions)

    # D-12: record what date this run assessed as of, where it came from, and
    # which date-gated rule bases were active — on every run, so historical
    # results stay explainable without re-deriving the gates.
    from app.tefca_registry.rce.quality_rules import (BR_NPI_TRTMNT_EFFECTIVE,
                                                      NPI_CASES_EFFECTIVE)
    _assessed = dataset["assessment_date"]
    run.assessment_metadata = {
        "assessment_date": _assessed.isoformat(),
        "source": ("pinned_param" if assessment_as_of is not None
                   else "pinned_env" if pinned is not None else "run_start"),
        "br_npi_trtmnt_basis_active": _assessed >= BR_NPI_TRTMNT_EFFECTIVE,
        "six_case_logic_active": _assessed >= NPI_CASES_EFFECTIVE,
    }
    if variant:
        # Only once an effective date exists: which FMT-003 version this run
        # used and why, so a 1.0.0 result after activation is never silent
        # (e.g. reason "snapshot_date_absent"). Absent while the variant is
        # inert, so such a run's metadata is what it was before.
        run.assessment_metadata = {
            **run.assessment_metadata,
            "fmt_003": {
                **variant["fmt_003"].as_dict(),
                "duplicate_of_intake_id": (
                    str(intake.duplicate_of_intake_id)
                    if getattr(intake, "duplicate_of_intake_id", None) else None),
            },
        }
    # The population (snapshot) date comes ONLY from authoritative, auditable delivery metadata
    # (source_metadata.snapshot_date, recorded by an authorised operator with its basis; see
    # delivery_routes snapshot-date). `received_at` is the registrant-stated RECEIPT date and
    # `created_at` the ingestion instant: neither is a population date, so neither is used.
    # Absent -> None: the deadline assessment stays unresolved rather than guessing.
    dataset["snapshot_date"] = snapshot_date_from_metadata(intake)

    # Per-record check results (issue-history slice). OFF by default; when off
    # nothing below this line differs from the behaviour before the slice.
    from app.core.config import settings as _settings
    record_results_on = bool(getattr(_settings, "ENABLE_RECORD_CHECK_RESULTS", False))
    # Only DECLARED record-scope rules are stored; an undeclared rule is "U"
    # for every record by construction (see record_check_results).
    result_rule_ids = frozenset(
        r.rule_id for r in RULES if r.scope != rcr.SCOPE_RUN)
    tracked_ids = frozenset(
        r.rule_id for r in RULES if r.declared and r.scope != rcr.SCOPE_RUN)
    result_rows: List[Dict[str, Any]] = []
    registry_watermark = (await _registry_watermark(db)) if record_results_on else None

    per_rule_evaluated: Dict[str, int] = {r.rule_id: 0 for r in RULES}
    per_rule_issues: Dict[str, int] = {r.rule_id: 0 for r in RULES}
    per_rule_ms: Dict[str, float] = {r.rule_id: 0.0 for r in RULES}
    per_rule_error: Dict[str, Optional[str]] = {r.rule_id: None for r in RULES}

    total_records = 0
    pending: List[Dict[str, Any]] = []
    sequence = 0
    now = datetime.utcnow()
    stamp = datetime.now(timezone.utc)

    total = int((await db.execute(
        select(func.count()).select_from(m.RceSourceRecord)
        .where(m.RceSourceRecord.source_intake_id == intake.id))).scalar() or 0)

    # ── dataset-level findings first, so they carry the lowest issue codes ──
    for finding in _dataset_level_findings(intake):
        sequence += 1
        pending.append(_issue_row(finding, intake.id, None, run.id, sequence,
                                  stamp, now, rule_versions))
        per_rule_issues[finding.rule_id] = per_rule_issues.get(finding.rule_id, 0) + 1

    # ── per-record evaluation, in line order for determinism ──
    for offset in range(0, total, BATCH_SIZE):
        records = (await db.execute(
            select(m.RceSourceRecord)
            .where(m.RceSourceRecord.source_intake_id == intake.id)
            .order_by(m.RceSourceRecord.line_number)
            .limit(BATCH_SIZE).offset(offset))).scalars().all()

        for record in records:
            total_records += 1
            ctx = RecordContext(
                line_number=record.line_number,
                parse_status=record.parse_status,
                field_count=record.field_count,
                values=dict(record.parsed or {}),
                dataset=dataset,
            )
            outcomes: Dict[str, str] = {}
            for rule in RULES:
                started = time.perf_counter()
                errored = False
                try:
                    findings = rule.evaluate(ctx) or []
                except Exception as exc:  # noqa: BLE001
                    # One rule failing must not stop the run or lose the other
                    # rules' findings for this record. The failure is recorded
                    # against that rule so it cannot pass as "found nothing".
                    per_rule_error[rule.rule_id] = f"{type(exc).__name__}: {exc}"
                    logger.warning("rule %s raised on line %s: %s",
                                   rule.rule_id, record.line_number, exc)
                    findings = []
                    errored = True
                per_rule_ms[rule.rule_id] += (time.perf_counter() - started) * 1000
                per_rule_evaluated[rule.rule_id] += 1
                if record_results_on and rule.rule_id in tracked_ids:
                    outcomes[rule.rule_id] = rcr.outcome_code_declared(
                        rule, ctx, findings, errored)
                for finding in findings:
                    sequence += 1
                    severity = rule.severity() if finding.severity is None else finding.severity
                    finding.severity = severity
                    pending.append(_issue_row(finding, intake.id, record.id,
                                              run.id, sequence, stamp, now,
                                              rule_versions))
                    per_rule_issues[rule.rule_id] += 1
            if record_results_on:
                # Validated before it is persisted: closed codes, rule ids
                # that belong to this run, and a rule_count that matches.
                rcr.validate_for_write(outcomes, len(outcomes), result_rule_ids)
                result_rows.append({
                    "run_id": run.id, "source_record_id": record.id,
                    "map_version": rcr.MAP_VERSION, "rule_count": len(outcomes),
                    "outcomes": outcomes})

        if len(pending) >= ISSUE_INSERT_BATCH:
            await _flush_issues(db, pending)
            pending = []
        if result_rows:
            await _flush_results(db, result_rows)
            result_rows = []

    if pending:
        await _flush_issues(db, pending)

    # ── per-rule execution history ──
    for rule in RULES:
        history = m.RceRuleExecutionHistory(
            run_id=run.id,
            rule_id=rule.rule_id,
            rule_version=rule_versions.get(rule.rule_id, rule.version),
            rule_category=rule.category,
            records_evaluated=per_rule_evaluated[rule.rule_id],
            issues_generated=per_rule_issues[rule.rule_id],
            execution_status="FAILED" if per_rule_error[rule.rule_id] else "COMPLETE",
            execution_duration_ms=int(per_rule_ms[rule.rule_id]),
            error=per_rule_error[rule.rule_id],
            executed_by=executed_by,
        )
        if record_results_on:
            # Everything needed to interpret a stored map without today's code.
            history.requires_hash = declaration_hash(rule)
            history.scope = rule.scope
            if rule.rule_id == "INT-002":
                history.coverage = {
                    "delivery_ids": len(dataset.get("known_source_ids") or ()),
                    "registry_oids": len(dataset.get("registry_oids") or ()),
                    "qhin_oids": len(dataset.get("qhin_oids") or ()),
                    # INT-002 resolves partOf against the registry, which changes
                    # between runs: a stamp of its state, so two runs are only
                    # comparable on INT-002 when the registry looked the same.
                    "registry_watermark": registry_watermark,
                }
        db.add(history)

    run.completed_at = datetime.utcnow()
    run.records_evaluated = total_records
    run.issues_generated = sequence
    run.run_status = "COMPLETE"
    await db.commit()

    return {
        "run_id": str(run.id),
        "intake_id": str(intake.id),
        "rule_set_version": RULE_SET_VERSION,
        "rule_config_hash": config_hash,
        "field_map_version": FIELD_MAP_VERSION,
        "records_evaluated": total_records,
        "records_in_delivery": total,
        "every_record_evaluated": total_records == total,
        "issues_generated": sequence,
        "rules_executed": len(RULES),
        "rules_failed": [r for r, e in per_rule_error.items() if e],
        "issues_by_rule": {r: n for r, n in per_rule_issues.items() if n},
    }


def _issue_row(finding: Finding, intake_id, record_id, run_id, sequence: int,
               stamp: datetime, now: datetime,
               rule_versions: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """`rule_versions` is the run's resolved map (see run_quality_engine): a rule
    in it is stamped with the version the run actually used; any other rule, and
    every rule when it is empty or None, with its registry version."""
    from app.tefca_registry.rce.quality_rules import RULE_BY_ID

    rule = RULE_BY_ID.get(finding.rule_id)
    registry_version = rule.version if rule else None
    return {
        "issue_code": issue_code(sequence, stamp, run_ref=run_id),
        "source_intake_id": intake_id,
        "source_record_id": record_id,
        "run_id": run_id,
        "rule_id": finding.rule_id,
        "rule_version": (rule_versions or {}).get(finding.rule_id, registry_version),
        "issue_type": finding.issue_type,
        "severity": finding.severity,
        "field_name": (finding.field_name or "")[:100] or None,
        "original_value": finding.original_value,
        "suggested_value": finding.suggested_value,
        "suggested_source": finding.suggested_source,
        "suggested_confidence": finding.suggested_confidence,
        "correction_authority": finding.correction_authority,
        "description": finding.description,
        "resolution": "OPEN",
        "created_at": now,
    }


async def _flush_issues(db, rows: List[Dict[str, Any]]) -> None:
    if rows:
        await db.execute(m.RceIssue.__table__.insert(), rows)


_RESULTS_COLUMNS = ["run_id", "source_record_id", "map_version", "rule_count", "outcomes"]

_RESULTS_INSERT = text(
    "INSERT INTO rce_record_check_results "
    "(run_id, source_record_id, map_version, rule_count, outcomes) "
    "SELECT CAST(:run_id AS uuid), t.rid, CAST(:map_version AS smallint), t.rc, t.o "
    "FROM unnest(CAST(:rids AS uuid[]), CAST(:rcs AS smallint[]), "
    "CAST(:outs AS jsonb[])) AS t(rid, rc, o)")


def _encode_outcomes(rows: List[Dict[str, Any]]) -> List[str]:
    """JSON text per row, encoded once per DISTINCT outcome combination.

    Nearly every record shares one of a handful of combinations (8 codes drawn
    from six letters), so memoising on the value tuple replaces tens of
    thousands of json.dumps calls with a dict lookup. The text is identical to
    a per-row dump (sorted keys, compact separators).
    """
    cache: Dict[tuple, str] = {}
    out = []
    for r in rows:
        items = tuple(r["outcomes"].items())
        text_ = cache.get(items)
        if text_ is None:
            text_ = cache[items] = json.dumps(r["outcomes"], sort_keys=True,
                                              separators=(",", ":"))
        out.append(text_)
    return out


async def _flush_results(db, rows: List[Dict[str, Any]]) -> None:
    """Insert per-record check results in the SAME transaction as the issues.

    Uses the driver's COPY on the session's own connection and transaction when
    it is available (asyncpg), otherwise a single unnest INSERT. Both are plain
    inserts into the same table: foreign keys and the primary key are enforced
    in either path, and nothing is committed here.
    """
    if not rows:
        return
    encoded = _encode_outcomes(rows)
    try:
        conn = await db.connection()
        raw = await conn.get_raw_connection()
        copy = getattr(raw.driver_connection, "copy_records_to_table", None)
    except Exception:  # noqa: BLE001 - fall back to the portable path
        copy = None
    if copy is not None:
        await copy("rce_record_check_results", columns=_RESULTS_COLUMNS, records=[
            (r["run_id"], r["source_record_id"], r["map_version"], r["rule_count"], j)
            for r, j in zip(rows, encoded)])
        return
    await db.execute(_RESULTS_INSERT, {
        "run_id": rows[0]["run_id"], "map_version": rows[0]["map_version"],
        "rids": [r["source_record_id"] for r in rows],
        "rcs": [r["rule_count"] for r in rows], "outs": encoded})


async def issue_summary(db, intake_id, *, run_id=None,
                        all_runs: bool = False) -> Dict[str, Any]:
    """Counts by severity, rule and resolution for one delivery.

    Scoped to the CURRENT quality run by default. Summing across every run a
    delivery has ever had would report one population twice — see
    `app.tefca_registry.rce.run_selection`. `all_runs=True` is the explicit
    audit view.
    """
    from app.tefca_registry.rce import run_selection

    scope = run_selection.issues_filter(intake_id, run_id=run_id,
                                        all_runs=all_runs)
    by_severity = dict((await db.execute(
        select(m.RceIssue.severity, func.count())
        .where(scope).group_by(m.RceIssue.severity))).all())
    by_rule = dict((await db.execute(
        select(m.RceIssue.rule_id, func.count())
        .where(scope).group_by(m.RceIssue.rule_id))).all())
    by_resolution = dict((await db.execute(
        select(m.RceIssue.resolution, func.count())
        .where(scope).group_by(m.RceIssue.resolution))).all())
    by_authority = dict((await db.execute(
        select(m.RceIssue.correction_authority, func.count())
        .where(scope).group_by(m.RceIssue.correction_authority))).all())
    total = sum(by_severity.values())
    return {
        "total": total,
        "by_severity": {k: int(v) for k, v in by_severity.items()},
        "by_rule": {k: int(v) for k, v in sorted(
            by_rule.items(), key=lambda kv: -kv[1])},
        "by_resolution": {k: int(v) for k, v in by_resolution.items()},
        "by_correction_authority": {k: int(v) for k, v in by_authority.items()},
    }

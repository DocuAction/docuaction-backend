"""FLG-07 IQVIA advisory result, per SUBMITTED delivery record (methodology v1.4, FLG-07 / Appendix D1).

WHY THIS EXISTS
---------------
FLG-07: "An approved IQVIA snapshot is compared on the submitted NPI (and CCN where no NPI hit): MATCHED,
MISSING_IDENTIFIER, NOT_FOUND, AMBIGUOUS or PROCESSING_ERROR. Advisory evidence only, with no automatic B1-B4
effect. IQVIA is looked up on the submitted identifiers, never on a suggested replacement NPI."

The HCO `/match` route cannot produce that result: it walks IQVIA rows (not delivery records), compares them
with REGISTRY identifiers (not the submitted values), and - called without an NPPES type lookup, as the route
does - writes no row for any NPI-bearing observation (`evaluate_npi_match` returns CANDIDATE with no candidate
list). So NOT_FOUND / MISSING_IDENTIFIER per record are unrepresentable there. This module answers FLG-07
directly, one outcome per delivery record, keyed on the record's own submitted NPI.

WHAT IT IS NOT
--------------
* Not identity confirmation and not a classification input: rows are pinned (CHECK constraints) to
  determination AUTOMATED_CANDIDATE_NOT_CONFIRMED, requires_analyst_review true, affects_verification false.
  A MATCHED is a lead; a NOT_FOUND is not noncompliance.
* Never repairs an identifier: the submitted value is classified as delivered (surrounding whitespace is noted,
  not hidden); a malformed or check-digit-failing value is PROCESSING_ERROR, never substituted.
* Never stores licensed IQVIA content: only the COUNT of distinct HCO records carrying the submitted NPI. The
  submitted NPI itself is stored masked (last four digits).
* CCN fallback: FLG-07 applies it "where no NPI hit" on a SUBMITTED CCN. The ONC RCE delivery layout carries no
  CCN field, so the fallback is recorded as not applicable rather than simulated.

PAGING
------
Keyset on `rce_source_records.line_number` (unique per intake). Each call evaluates at most `limit` records
strictly after `after_line` and returns `next_after_line`; the caller passes it back. Rows already persisted for
(snapshot, record, run_id) are skipped by the UNIQUE key (ON CONFLICT DO NOTHING), so a re-sent page never
duplicates and never re-reads earlier pages when the cursor is passed.
"""
from __future__ import annotations

import re
import uuid
from typing import Any, Dict, Optional, Sequence

from sqlalchemy import (Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, String, Text,
                        UniqueConstraint, func, select, text)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.database import Base

TABLE = "iqvia_flg07_record_outcome"
DETERMINATION = "AUTOMATED_CANDIDATE_NOT_CONFIRMED"
MATCHED = "MATCHED"
MISSING_IDENTIFIER = "MISSING_IDENTIFIER"
NOT_FOUND = "NOT_FOUND"
AMBIGUOUS = "AMBIGUOUS"
PROCESSING_ERROR = "PROCESSING_ERROR"
OUTCOMES = (MATCHED, MISSING_IDENTIFIER, NOT_FOUND, AMBIGUOUS, PROCESSING_ERROR)
MAX_LIMIT = 5000
#: asyncpg refuses more than 32,767 bound parameters in one statement, and `values(rows)` binds every cell of every
#: row (14 per row here: 5,000 rows would be 70,000). A page is therefore inserted in sub-statements inside the
#: page's one transaction - same trap and remedy as `iqvia_import._stage_rows`. `limit` stays a page-size knob.
ASYNCPG_MAX_PARAMS = 32767
MAX_ROWS_PER_STATEMENT = 1000
LOOKUP_NORMALIZATION_TRIM = "TRIM_SURROUNDING_WHITESPACE_FOR_LOOKUP_ONLY"
LOOKUP_NORMALIZATION_NONE = "NONE"
NORMALIZATION_BASIS = "Methodology v1.4, Matching order: documented trimming permitted; no identifier repair"
CCN_FALLBACK = "NOT_APPLICABLE: the delivery layout carries no submitted CCN"


class IqviaFlg07RecordOutcome(Base):
    __tablename__ = TABLE

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_snapshot_id = Column(UUID(as_uuid=True), ForeignKey("source_snapshot.id", ondelete="RESTRICT"),
                                nullable=False)
    root_snapshot_id = Column(UUID(as_uuid=True), nullable=False)
    snapshot_sha256_prefix = Column(String(12), nullable=False)
    source_intake_id = Column(UUID(as_uuid=True), ForeignKey("rce_source_intakes.id", ondelete="RESTRICT"),
                              nullable=False)
    source_record_id = Column(UUID(as_uuid=True), ForeignKey("rce_source_records.id", ondelete="RESTRICT"),
                              nullable=False)
    line_number = Column(Integer, nullable=False)
    #: the record's linked entity at run time (NULL for a held / unlinked record); provenance only
    entity_id = Column(UUID(as_uuid=True), nullable=True)
    run_id = Column(String(64), nullable=False)
    outcome = Column(String(24), nullable=False)
    #: masked submitted identifier, basis and notes (never IQVIA content)
    identifier_basis = Column(JSONB, nullable=False)
    hco_record_count = Column(Integer, nullable=True)
    reason = Column(Text, nullable=False)
    determination = Column(String(40), nullable=False, server_default=text(f"'{DETERMINATION}'"))
    requires_analyst_review = Column(Boolean, nullable=False, server_default=text("true"))
    affects_verification = Column(Boolean, nullable=False, server_default=text("false"))
    created_by = Column(String(320), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("source_snapshot_id", "source_record_id", "run_id", name="uq_iqvia_flg07_snapshot_record_run"),
        CheckConstraint("affects_verification = false", name="ck_iqvia_flg07_not_verification"),
        CheckConstraint("requires_analyst_review = true", name="ck_iqvia_flg07_needs_review"),
        CheckConstraint(f"determination = '{DETERMINATION}'", name="ck_iqvia_flg07_determination"),
        CheckConstraint("outcome IN ('MATCHED','MISSING_IDENTIFIER','NOT_FOUND','AMBIGUOUS','PROCESSING_ERROR')",
                        name="ck_iqvia_flg07_outcome"),
    )


def mask(value: str) -> str:
    """Last four characters only for an NPI-length (or longer) value; anything shorter is fully masked, so a short
    junk value is never stored verbatim."""
    v = value.strip()
    if len(v) < 10:
        return "*" * len(v)
    return ("*" * (len(v) - 4)) + v[-4:]


def submitted_npi(parsed: Optional[Dict[str, Any]], npi_column: Optional[str]) -> Optional[str]:
    """The NPI exactly as the delivery carried it. Intake stores `rce_source_records.npi` STRIPPED
    (`reader.ParsedLine.get`), while `parsed` keeps the delivered cell verbatim; FLG-07 classifies the delivered
    value so a whitespace normalization is visible and recorded. Falls back to the column when `parsed` lacks it."""
    if isinstance(parsed, dict) and "NPI" in parsed:
        return parsed.get("NPI")
    return npi_column


def rows_per_statement(cols_per_row: int) -> int:
    return max(1, min(ASYNCPG_MAX_PARAMS // max(1, cols_per_row), MAX_ROWS_PER_STATEMENT))


def classify_submitted(raw: Optional[str], parse_status: Optional[str] = "ok") -> Dict[str, Any]:
    """The identifier half of FLG-07, decided on the submitted value exactly as delivered. Returns
    {"lookup": npi-to-look-up or None, "outcome": terminal outcome or None, "reason", "basis"}.

    A line the intake could not parse cleanly (`parse_status` other than "ok") is PROCESSING_ERROR: its NPI
    column is unknown, not absent, so it is never reported as MISSING_IDENTIFIER and never looked up."""
    from app.tefca_registry.rce.source_matching import validate_npi

    raw = "" if raw is None else str(raw)
    value = raw.strip()
    trimmed = bool(value) and value != raw
    basis = {"basis": "SUBMITTED_NPI", "submitted_masked": mask(value),
             "submitted_had_outer_whitespace": trimmed,
             # The submitted value itself is never altered (rce_source_records is read-only here). The only
             # normalization is removing surrounding whitespace for the advisory LOOKUP KEY, which methodology v1.4
             # "Matching order" permits: "apply documented trimming without silently repairing an invalid
             # identifier". Inner characters are never changed; a malformed value stays PROCESSING_ERROR.
             "lookup_normalization": LOOKUP_NORMALIZATION_TRIM if trimmed else LOOKUP_NORMALIZATION_NONE,
             "normalization_basis": NORMALIZATION_BASIS,
             "source_value_modified": False,
             "ccn_fallback": CCN_FALLBACK}
    if parse_status not in (None, "ok"):
        basis["parse_status"] = str(parse_status)
        return {"lookup": None, "outcome": PROCESSING_ERROR, "basis": basis,
                "reason": f"source line parse status is {parse_status}; the submitted NPI cannot be relied on"}
    if not value:
        return {"lookup": None, "outcome": MISSING_IDENTIFIER, "basis": basis,
                "reason": "no NPI submitted (and no submitted CCN in this layout)"}
    if not re.fullmatch(r"\d{10}", value):
        kind = "more than one value" if re.search(r"[,;/| ]", value) else "not a 10-digit NPI"
        return {"lookup": None, "outcome": PROCESSING_ERROR, "basis": basis,
                "reason": f"submitted NPI is {kind}; not repaired or split"}
    ok, why = validate_npi(value)
    if not ok:
        return {"lookup": None, "outcome": PROCESSING_ERROR, "basis": basis,
                "reason": f"submitted NPI fails validation ({why}); not repaired"}
    return {"lookup": value, "outcome": None, "basis": basis, "reason": ""}


def outcome_for_count(n: int) -> Dict[str, str]:
    """The lookup half: distinct HCO records in the approved snapshot carrying the submitted NPI."""
    if n == 0:
        return {"outcome": NOT_FOUND, "reason": "no HCO record in the approved snapshot carries the submitted NPI "
                                                "(not evidence of noncompliance)"}
    if n == 1:
        return {"outcome": MATCHED, "reason": "exactly one HCO record carries the submitted NPI "
                                              "(advisory lead; not identity confirmation)"}
    return {"outcome": AMBIGUOUS, "reason": f"{n} HCO records carry the submitted NPI; analyst review"}


async def store_state(db) -> str:
    row = (await db.execute(text(
        "SELECT to_regclass('public.iqvia_flg07_record_outcome') IS NOT NULL, CASE WHEN to_regclass('public.iqvia_flg07_record_outcome') IS NULL "
        "THEN false ELSE has_table_privilege('public.iqvia_flg07_record_outcome', 'INSERT') END"))).one()
    return "NOT_APPLIED" if not row[0] else ("WRITABLE" if row[1] else "UNWRITABLE")


async def run_batch(db, *, snapshot_id, intake_id, run_id: str, actor: str, limit: int = 1000,
                    after_line: Optional[int] = None) -> Dict[str, Any]:
    """Evaluate up to `limit` delivery records strictly after `after_line` (keyset), persist one advisory row per
    record (idempotent per snapshot+record+run), commit, and return counts plus the resume cursor."""
    from app.tefca_registry.rce import iqvia_match as im
    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce import snapshot_models as sm

    if not (1 <= int(limit) <= MAX_LIMIT):
        raise ValueError(f"limit must be 1..{MAX_LIMIT}")
    snap = await db.get(sm.SourceSnapshot, snapshot_id)
    if snap is None:
        raise ValueError(f"no snapshot {snapshot_id}")
    if snap.source_system != sm.SOURCE_IQVIA_HCO:
        raise ValueError(f"snapshot {snapshot_id} is {snap.source_system}, not {sm.SOURCE_IQVIA_HCO}")
    if snap.status not in sm.SNAPSHOT_EFFECTIVE:
        raise ValueError(f"snapshot {snapshot_id} is {snap.status}; only an APPROVED snapshot may be compared")
    root = await im._observation_root_snapshot_id(db, snap)
    if await db.get(m.RceSourceIntake, intake_id) is None:
        raise ValueError(f"no source intake {intake_id}")

    R = m.RceSourceRecord
    q = (select(R.id, R.line_number, R.npi, R.parsed, R.parse_status, R.canonical_entity_id)
         .where(R.source_intake_id == intake_id)
         .order_by(R.line_number).limit(int(limit)))
    if after_line is not None:
        q = q.where(R.line_number > int(after_line))
    records = (await db.execute(q)).all()
    summary: Dict[str, Any] = {"snapshot_id": str(snapshot_id), "root_snapshot_id": str(root), "run_id": run_id,
                               "after_line": after_line, "evaluated": 0, "persisted": 0, "already_persisted": 0,
                               "by_outcome": {o: 0 for o in OUTCOMES}, "first_line": None,
                               "next_after_line": after_line, "done": False}
    if not records:
        summary["done"] = True
        await db.commit()
        return summary

    decided = [(r, classify_submitted(submitted_npi(r.parsed, r.npi), r.parse_status)) for r in records]
    lookups = sorted({d["lookup"] for _, d in decided if d["lookup"]})
    counts: Dict[str, int] = {}
    if lookups:
        counts = {k: int(n) for k, n in (await db.execute(text(
            "SELECT trim(npi), count(DISTINCT source_record_key) FROM iqvia_hco_observation "
            "WHERE source_snapshot_id = :root AND trim(npi) = ANY(:npis) GROUP BY 1"),
            {"root": root, "npis": lookups})).all()}
    rows = []
    for r, d in decided:
        n = None
        if d["outcome"] is None:
            n = counts.get(d["lookup"], 0)
            d = {**d, **outcome_for_count(n)}
            if d["basis"]["lookup_normalization"] == LOOKUP_NORMALIZATION_TRIM:
                d["reason"] += ("; lookup used the submitted NPI with surrounding whitespace removed (documented "
                                "normalization; the submitted value is unchanged)")
        summary["by_outcome"][d["outcome"]] += 1
        rows.append({"id": uuid.uuid4(), "source_snapshot_id": snap.id, "root_snapshot_id": root,
                     "snapshot_sha256_prefix": (snap.sha256 or "")[:12], "source_intake_id": intake_id,
                     "source_record_id": r.id, "line_number": r.line_number, "entity_id": r.canonical_entity_id,
                     "run_id": run_id, "outcome": d["outcome"], "identifier_basis": d["basis"],
                     "hco_record_count": n, "reason": d["reason"], "created_by": (actor or "UNKNOWN")[:320]})
    step = rows_per_statement(len(rows[0]))
    persisted = 0
    for start in range(0, len(rows), step):
        res = await db.execute(pg_insert(IqviaFlg07RecordOutcome.__table__).values(rows[start:start + step])
                               .on_conflict_do_nothing(constraint="uq_iqvia_flg07_snapshot_record_run")
                               .returning(IqviaFlg07RecordOutcome.__table__.c.id))
        persisted += len(res.fetchall())
    await db.commit()
    summary.update(evaluated=len(records), persisted=persisted, already_persisted=len(records) - persisted,
                   first_line=records[0].line_number, next_after_line=records[-1].line_number,
                   done=len(records) < int(limit))
    return summary


async def run_totals(db, *, snapshot_id, intake_id, run_id: str) -> Dict[str, Any]:
    """Committed totals for one run (counts only) - the server-side progress checkpoint."""
    rows = (await db.execute(text(
        "SELECT outcome, count(*), count(DISTINCT source_record_id), max(line_number) FROM iqvia_flg07_record_outcome "
        "WHERE source_snapshot_id = :s AND source_intake_id = :i AND run_id = :r GROUP BY 1"),
        {"s": snapshot_id, "i": intake_id, "r": run_id})).all()
    by = {o: 0 for o in OUTCOMES}
    total = distinct = 0
    last = None
    for o, n, d, mx in rows:
        by[o] = int(n)
        total += int(n)
        distinct += int(d)
        last = mx if last is None or (mx is not None and mx > last) else last
    # `done` from run_batch only means a short page; completeness is distinct persisted records == the intake's
    # source records (a caller-supplied cursor that skipped lines shows up here as missing_records > 0).
    expected = int((await db.execute(text(
        "SELECT count(*) FROM rce_source_records WHERE source_intake_id = :i"), {"i": intake_id})).scalar() or 0)
    return {"run_id": run_id, "rows": total, "distinct_records": distinct, "by_outcome": by,
            "max_line_persisted": last, "expected_records": expected,
            "missing_records": max(expected - distinct, 0), "complete": expected > 0 and distinct == expected}


def summary_counts_only(summary: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in summary.items() if k not in ("details",)}


__all__: Sequence[str] = ("OUTCOMES", "classify_submitted", "outcome_for_count", "run_batch", "run_totals",
                          "store_state", "IqviaFlg07RecordOutcome", "TABLE")

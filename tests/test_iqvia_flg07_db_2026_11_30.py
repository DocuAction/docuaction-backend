"""FLG-07 per-record IQVIA advisory result against a real (rolled-back) database. All data synthetic.

Pins the defect this lane exists to avoid (2026-11-10: five HCO /match installments each re-read the same first
10,000 rows): bounded pages advance strictly, every record is evaluated exactly once per run, a re-sent page
duplicates nothing, outcomes come from the SUBMITTED value, attribution names the approved snapshot and its
observation root, and no source record or identifier is touched.
"""
from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.tefca_registry.rce import iqvia_flg07 as flg
from app.tefca_registry.rce import iqvia_import as ii
from app.tefca_registry.rce import models as m
from app.tefca_registry.rce import source_matching as sx
from rce_traceability_support import (NPI_BAD_CHECKSUM, NPI_REGISTERED, NPI_VALID_OTHER, SYN,  # noqa: F401
                                      make_rows, rolled_back_db, seed_intake)
from test_iqvia_import import HCO_HEADER, _User, write_csv

pytestmark = pytest.mark.regression


def _valid_npi(nine: str) -> str:
    digits = [int(d) for d in "80840" + nine]
    total = 0
    for i, d in enumerate(reversed(digits)):
        d = d * 2 if i % 2 == 0 else d
        total += d - 9 if d > 9 else d
    return nine + str((10 - total % 10) % 10)


NPI_NOT_IN_HCO = _valid_npi("123456780")
SUBMITTED = [NPI_REGISTERED, NPI_VALID_OTHER, NPI_NOT_IN_HCO, "", NPI_BAD_CHECKSUM,
             f"{NPI_REGISTERED},{NPI_VALID_OTHER}", f" {NPI_REGISTERED}"]
EXPECTED = ["MATCHED", "AMBIGUOUS", "NOT_FOUND", "MISSING_IDENTIFIER", "PROCESSING_ERROR", "PROCESSING_ERROR",
            "MATCHED"]


async def _seed_like_production_intake(db, rows):
    """Area 1 rows shaped exactly as `intake.py` writes them: `parsed` keeps each delivered cell verbatim while
    the lifted `npi` column is `ParsedLine.get("NPI") or None` - i.e. STRIPPED. (The shared `seed_intake` helper
    stores the column unstripped, which would hide the whitespace-provenance path this lane must record.)"""
    import hashlib
    import uuid
    from app.tefca_registry.rce.reader import ParsedLine
    from rce_traceability_support import RCE_FIELDS

    intake_id, _ = await seed_intake(db, [], with_job=False)
    for index, r in enumerate(rows, start=1):
        raw = "|".join(r[f] for f in RCE_FIELDS)
        line = ParsedLine(line_number=index + 1, raw_line=raw, values=[r[f] for f in RCE_FIELDS],
                          parsed=dict(r), field_count=len(RCE_FIELDS))
        db.add(m.RceSourceRecord(
            id=uuid.uuid4(), source_intake_id=intake_id, line_number=line.line_number, raw_line=raw,
            parsed=line.parsed, record_sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            source_rce_id=line.get("id") or None, tefcaid=line.get("TEFCAID") or None,
            hcid=line.get("HCID") or None, npi=(line.get("NPI") or None),
            field_count=line.field_count, parse_status="ok", promotion_status="pending"))
    await db.flush()
    return intake_id


async def _setup(db, tmp_path):
    rows = make_rows(len(SUBMITTED), arc="9.99.777.307")
    for r, npi in zip(rows, SUBMITTED):
        r["NPI"] = npi
    intake_id = await _seed_like_production_intake(db, rows)
    hco = [[f"{SYN}-F7-A", NPI_REGISTERED, "", f"{SYN} One", "02101"],
           [f"{SYN}-F7-B", NPI_VALID_OTHER, "", f"{SYN} Two a", "02101"],
           [f"{SYN}-F7-C", NPI_VALID_OTHER, "", f"{SYN} Two b", "02101"],
           [f"{SYN}-F7-D", "", "", f"{SYN} No id", "02101"]]
    f = write_csv(tmp_path / "flg07.csv", HCO_HEADER, hco)
    imported = await ii.import_hco_csv(db, file_path=f, label=f"{SYN}-flg07", created_by=SYN)
    approved = await sx.approve_snapshot(db, imported.snapshot_id, user=_User("qalead", "qa@example.test"),
                                         approval_ref=f"{SYN}-ref-flg07")
    return intake_id, imported.snapshot_id, approved


async def _outcomes(db, approved, intake_id, run_id):
    T = flg.IqviaFlg07RecordOutcome
    return (await db.execute(select(T.line_number, T.outcome, T.root_snapshot_id, T.hco_record_count)
                             .where(T.source_snapshot_id == approved.id, T.source_intake_id == intake_id,
                                    T.run_id == run_id).order_by(T.line_number))).all()


class TestFlg07Lane:
    async def test_bounded_pages_advance_strictly_and_cover_every_record_once(self, rolled_back_db, tmp_path):
        db = rolled_back_db
        intake_id, root, approved = await _setup(db, tmp_path)
        seen, cursor, pages = [], None, 0
        while True:
            s = await flg.run_batch(db, snapshot_id=approved.id, intake_id=intake_id, run_id="R1", actor=SYN,
                                    limit=3, after_line=cursor)
            if s["evaluated"]:
                assert cursor is None or s["first_line"] > cursor          # strictly after the cursor
                seen.append((s["first_line"], s["next_after_line"]))
                pages += 1
            cursor = s["next_after_line"]
            if s["done"]:
                break
        assert pages == 3                                                  # 7 records / 3 per page
        assert seen == [(2, 4), (5, 7), (8, 8)]                            # no page repeats an earlier range
        rows = await _outcomes(db, approved, intake_id, "R1")
        assert [r.line_number for r in rows] == list(range(2, 9))          # every record exactly once
        assert [r.outcome for r in rows] == EXPECTED
        assert all(r.root_snapshot_id == root for r in rows)               # observation root attributed
        assert [r.hco_record_count for r in rows] == [1, 2, 0, None, None, None, 1]

    async def test_resent_page_duplicates_nothing_and_a_new_run_is_separate(self, rolled_back_db, tmp_path):
        db = rolled_back_db
        intake_id, _, approved = await _setup(db, tmp_path)
        first = await flg.run_batch(db, snapshot_id=approved.id, intake_id=intake_id, run_id="R1", actor=SYN,
                                    limit=5)
        again = await flg.run_batch(db, snapshot_id=approved.id, intake_id=intake_id, run_id="R1", actor=SYN,
                                    limit=5)
        assert first["persisted"] == 5 and again["persisted"] == 0 and again["already_persisted"] == 5
        other = await flg.run_batch(db, snapshot_id=approved.id, intake_id=intake_id, run_id="R2", actor=SYN,
                                    limit=5)
        assert other["persisted"] == 5
        totals = await flg.run_totals(db, snapshot_id=approved.id, intake_id=intake_id, run_id="R1")
        assert totals["rows"] == totals["distinct_records"] == 5
        assert totals["expected_records"] == len(SUBMITTED) and totals["missing_records"] == 2
        assert totals["complete"] is False

    async def test_page_split_into_sub_statements_persists_each_record_once(self, rolled_back_db, tmp_path,
                                                                           monkeypatch):
        # The asyncpg 32,767-parameter cap forces sub-statements on big pages; force them on a small page here.
        db = rolled_back_db
        intake_id, _, approved = await _setup(db, tmp_path)
        monkeypatch.setattr(flg, "MAX_ROWS_PER_STATEMENT", 2)
        s = await flg.run_batch(db, snapshot_id=approved.id, intake_id=intake_id, run_id="R1", actor=SYN, limit=50)
        assert s["evaluated"] == s["persisted"] == len(SUBMITTED) and s["done"] is True
        again = await flg.run_batch(db, snapshot_id=approved.id, intake_id=intake_id, run_id="R1", actor=SYN,
                                    limit=50)
        assert again["persisted"] == 0 and again["already_persisted"] == len(SUBMITTED)
        totals = await flg.run_totals(db, snapshot_id=approved.id, intake_id=intake_id, run_id="R1")
        assert totals["complete"] is True and totals["missing_records"] == 0
        assert [r.outcome for r in await _outcomes(db, approved, intake_id, "R1")] == EXPECTED

    async def test_unknown_intake_is_refused_not_reported_done(self, rolled_back_db, tmp_path):
        import uuid
        db = rolled_back_db
        _, _, approved = await _setup(db, tmp_path)
        with pytest.raises(ValueError):
            await flg.run_batch(db, snapshot_id=approved.id, intake_id=uuid.uuid4(), run_id="R1", actor=SYN, limit=5)

    async def test_source_records_are_untouched_and_pending_snapshot_refused(self, rolled_back_db, tmp_path):
        db = rolled_back_db
        intake_id, root, approved = await _setup(db, tmp_path)
        from app.tefca_registry.rce import traceability_models as tm
        R = m.RceSourceRecord
        cols = select(R.npi, R.parsed, R.raw_line).where(R.source_intake_id == intake_id).order_by(R.line_number)
        before = [tuple(x) for x in (await db.execute(cols)).all()]
        issues_before = (await db.execute(select(func.count()).select_from(m.RceIssue))).scalar()
        dispo_before = (await db.execute(select(func.count()).select_from(tm.RceDispositionEvent))).scalar()
        await flg.run_batch(db, snapshot_id=approved.id, intake_id=intake_id, run_id="R1", actor=SYN, limit=50)
        after = [tuple(x) for x in (await db.execute(cols)).all()]
        assert before == after                                  # npi column, parsed cell and raw line untouched
        assert after[-1][1]["NPI"] == f" {NPI_REGISTERED}"     # delivered cell still padded (never corrected)
        assert after[-1][0] == NPI_REGISTERED                   # intake's stripped column, as production stores it
        # no issue (B1-B4 input) and no disposition is written by the advisory lane
        assert (await db.execute(select(func.count()).select_from(m.RceIssue))).scalar() == issues_before
        assert (await db.execute(select(func.count()).select_from(tm.RceDispositionEvent))).scalar() == dispo_before
        T = flg.IqviaFlg07RecordOutcome
        padded = (await db.execute(select(T.identifier_basis, T.reason).where(
            T.source_intake_id == intake_id, T.run_id == "R1", T.line_number == 8))).one()
        assert padded.identifier_basis["lookup_normalization"] == flg.LOOKUP_NORMALIZATION_TRIM
        assert padded.identifier_basis["source_value_modified"] is False
        assert "surrounding whitespace removed" in padded.reason and "not identity confirmation" in padded.reason
        with pytest.raises(ValueError):
            await flg.run_batch(db, snapshot_id=root, intake_id=intake_id, run_id="R9", actor=SYN, limit=5)
        n = (await db.execute(select(func.count()).select_from(flg.IqviaFlg07RecordOutcome).where(
            flg.IqviaFlg07RecordOutcome.run_id == "R9"))).scalar()
        assert n == 0

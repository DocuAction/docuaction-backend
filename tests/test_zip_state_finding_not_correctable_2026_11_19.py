"""A ZIP/state mismatch (FMT-003) takes no corrected value (2026-11-19).

Owner decision: the finding alone cannot say which of the two fields is wrong,
so it is not correctable through the API or the UI; corrections stay available
through the finding for the field itself.

Observed on DEV, build af288dd, synthetic finding DQ-20260930-6a2df06e-000016,
request e29dd2bc-0585-428a-a521-fd45111442a1: the finding stores the PAIR
"75003 / CO" against field `address_postalCode`, so the staleness guard could
never match it to the postal-code column; every "Correct with value" was
refused as stale and moved the finding to UNDER_REVIEW.

The finding's correction authority is NOT changed (it stays HUMAN_REQUIRED,
so it still opens a review case and no rule or rule-set version moves). What
is removed is "Correct with value": `quality_rules.NON_CORRECTABLE_RULES`,
enforced by `curation`. Existing rows and new rows are therefore treated the
same. Each case runs with deferred processing on and off.
"""

# ruff: noqa: F811 - the imported `flag` fixture is used as a test argument
from __future__ import annotations

import uuid

import pytest
from support_delivery_api import headers_for, run
from test_refused_correction_leaves_no_decision_2026_11_19 import (  # noqa: F401 - fixtures
    BASE,
    REASON,
    _module_cleanup,
    _set_issue,
    assert_nothing_recorded,
    correct,
    flag,
    fresh_delivery,
    ledger_item,
    state,
)

pytestmark = pytest.mark.usefixtures("db_required")

ZIP, STATE = "75003", "CO"


async def _set_address(issue_id, *, postal_code, state_code):
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.tefca_registry.rce import models as m

    async with async_session_maker() as db:
        issue = await db.get(m.RceIssue, uuid.UUID(issue_id))
        curated = (
            await db.execute(
                select(m.RceCuratedRecord).where(
                    m.RceCuratedRecord.source_record_id == issue.source_record_id
                )
            )
        ).scalar_one()
        curated.address_postal_code = postal_code
        curated.address_state = state_code
        await db.commit()


async def _address(issue_id):
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.tefca_registry.rce import models as m

    async with async_session_maker() as db:
        issue = await db.get(m.RceIssue, uuid.UUID(issue_id))
        curated = (
            await db.execute(
                select(m.RceCuratedRecord).where(
                    m.RceCuratedRecord.source_record_id == issue.source_record_id
                )
            )
        ).scalar_one()
        return curated.address_postal_code, curated.address_state


def zip_state_finding():
    """A delivery whose first finding is a ZIP/state mismatch as the rule
    stores it: field `address_postalCode`, value "<zip> / <state>"."""
    d = fresh_delivery()
    issue_id = d["issue_ids"][0]
    run(_set_address(issue_id, postal_code=ZIP, state_code=STATE))
    run(
        _set_issue(
            issue_id,
            rule_id="FMT-003",
            issue_type="ZIP_STATE_MISMATCH",
            severity="MEDIUM",
            field_name="address_postalCode",
            original_value=f"{ZIP} / {STATE}",
            correction_authority="HUMAN_REQUIRED",
        )
    )
    return d, issue_id


def test_the_rule_still_asks_for_human_review_and_is_listed_as_not_correctable():
    """Authority and version are unchanged: the finding still opens a review
    case. Only the correction is removed."""
    from app.tefca_registry.rce import quality_rules as qr

    assert "FMT-003" in qr.NON_CORRECTABLE_RULES
    assert qr.NON_CORRECTABLE_RULES.isdisjoint(qr.AUTO_SAFE_RULES)
    # The emitted authority (HUMAN_REQUIRED) is pinned by
    # tests/test_rce_pipeline.py::test_zip_state_mismatch_is_reported_not_corrected.
    # Still 1.0.0. The prefix-201 correction (2026-12-05) is a PROPOSED 1.1.0
    # variant that is inert until an effective date is approved; it does not
    # change the registry version (tests/test_fmt003_effective_date_protection_2026_12_05.py).
    assert qr.RULE_BY_ID["FMT-003"].version == "1.0.0"


async def _recompute_and_read_status(intake_id, issue_id):
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.tefca_registry.rce import curation
    from app.tefca_registry.rce import models as m

    async with async_session_maker() as db:
        issue = await db.get(m.RceIssue, uuid.UUID(issue_id))
        run_id, record_id = issue.run_id, issue.source_record_id
        await curation.recompute_hold_status(db, uuid.UUID(intake_id), run_id=run_id)
    async with async_session_maker() as db:
        rows = (await db.execute(
            select(m.RceCuratedRecord.source_record_id, m.RceCuratedRecord.record_status)
            .where(m.RceCuratedRecord.source_intake_id == uuid.UUID(intake_id)))).all()
    return {str(r): s for r, s in rows}, str(record_id)


def test_a_201_zip_recorded_as_dc_is_medium_and_does_not_hold_the_record():
    """The PROPOSED FMT-003 1.1.0 variant (inert by default) reports 20152 / DC
    in a run that resolved to it. The finding the rule itself produces is
    MEDIUM, and a MEDIUM finding never holds a record: with it as the record's
    only finding, the record is released from HELD, while a record still
    carrying a HIGH finding stays HELD."""
    from app.tefca_registry.rce import quality_rules as qr

    ctx = qr.RecordContext(line_number=2, parse_status="ok", field_count=41,
                           values={"address_postalCode": "20152", "address_state": "DC"},
                           dataset={qr.RULE_VERSIONS_KEY: {"FMT-003": qr.FMT_003_V1_1}})
    (finding,) = qr.RULE_BY_ID["FMT-003"].evaluate(ctx)
    assert finding.severity == "MEDIUM"

    d = fresh_delivery()  # every seeded record is HELD by one HIGH NPI finding
    issue_id = d["issue_ids"][0]
    run(_set_address(issue_id, postal_code="20152", state_code="DC"))
    run(
        _set_issue(
            issue_id,
            rule_id=finding.rule_id,
            rule_version=qr.FMT_003_V1_1,
            issue_type=finding.issue_type,
            severity=finding.severity,
            field_name=finding.field_name,
            original_value=finding.original_value,
            correction_authority=finding.correction_authority,
            description=finding.description,
        )
    )

    statuses, record_id = run(_recompute_and_read_status(d["intake_id"], issue_id))

    assert statuses[record_id] != "HELD", statuses
    others = [s for r, s in statuses.items() if r != record_id]
    assert others and all(s == "HELD" for s in others), statuses
    assert run(_address(issue_id)) == ("20152", "DC")  # nothing corrected


def test_a_correction_is_refused_and_records_nothing(client, flag):
    """Refused before anything is written. It is no longer moved to
    UNDER_REVIEW by the staleness guard, which is never reached."""
    d, issue_id = zip_state_finding()
    before = state(issue_id)

    r = correct(client, issue_id, "80202")

    assert r.status_code == 409, r.text
    assert "does not establish which of the two values is wrong" in r.text
    assert_nothing_recorded(client, d, issue_id, before)
    assert run(_address(issue_id)) == (ZIP, STATE)


def test_the_ledger_tells_the_ui_not_to_offer_a_correction(client, flag):
    d, issue_id = zip_state_finding()

    item = ledger_item(client, d, issue_id)

    assert item["can_correct"] is False
    assert "does not establish which of the two values is wrong" in item["cannot_correct_reason"]
    assert item["can_dispose"] is True  # it can still be accepted or rejected
    other = ledger_item(client, d, d["issue_ids"][2])  # an ordinary NPI finding
    assert other["can_correct"] is True and other["cannot_correct_reason"] is None


def test_the_finding_can_still_be_accepted_without_changing_the_address(client, flag):
    d, issue_id = zip_state_finding()

    r = client.post(
        f"{BASE}/issues/{issue_id}/dispositions",
        json={"decision": "ACCEPT", "reason": REASON},
        headers=headers_for("reviewer"),
    )

    assert r.status_code in (200, 202), r.text
    after = state(issue_id)
    assert after["resolution"] == "RESOLVED" and after["corrections"] == 0
    assert run(_address(issue_id)) == (ZIP, STATE)
    decisions = ledger_item(client, d, issue_id)["issue_decisions"]
    assert [x["decision"] for x in decisions] == ["ACCEPT"]


def test_the_postal_code_is_still_correctable_through_its_own_finding(client, flag):
    """A finding about the field itself stores that field's value, so the
    staleness guard matches and the correction is applied."""
    d = fresh_delivery()
    issue_id = d["issue_ids"][0]
    run(_set_address(issue_id, postal_code="7500", state_code="TX"))
    run(
        _set_issue(
            issue_id,
            rule_id="FMT-001",
            issue_type="ZIP_FORMAT",
            severity="MEDIUM",
            field_name="address_postalCode",
            original_value="7500",
            correction_authority="HUMAN_REQUIRED",
        )
    )

    r = correct(client, issue_id, "75003")

    assert r.status_code in (200, 202), r.text
    assert run(_address(issue_id)) == ("75003", "TX")
    after = state(issue_id)
    assert after["resolution"] == "RESOLVED" and after["corrections"] == 1


def test_a_field_with_no_curated_column_is_not_offered_a_correction_either(client, flag):
    """The DEV case behind the refused-correction fix (PUR-001 on
    `purposesofuse`): the ledger now says so before anyone tries."""
    d = fresh_delivery()
    issue_id = d["issue_ids"][0]
    run(_set_issue(issue_id, rule_id="PUR-001", field_name="purposesofuse"))

    item = ledger_item(client, d, issue_id)

    assert item["can_correct"] is False
    assert "does not map to a curated column" in item["cannot_correct_reason"]
    assert item["correction_authority"] == "HUMAN_REQUIRED"  # as stored


# ── FMT-003 version stamping on a real database (2026-12-06) ─────────────────
# The no-database file (test_fmt003_effective_date_protection_2026_12_05.py)
# shows what the engine WRITES through a stand-in session. These show that
# PostgreSQL stores it and reads it back: the run's rule_config_hash (written at
# INSERT), the per-rule history row, every FMT-003 issue and the JSONB
# assessment_metadata. The effective date is set only inside each test.

from rce_traceability_support import make_rows, rolled_back_db, seed_intake  # noqa: E402,F401

_MAIN_HASH = "93c49ab818a0431a7aac74bdd68183acfc0975189e0aa3eabe2ceaead291dd81"
_V1_1_HASH = "592132a2fe922bb72c69aa0aaa7e30f0156d506cd63092631ad3fa109dc0291d"
_AUDITED = {"snapshot_date_basis": "synthetic transmittal naming the extract date",
            "snapshot_date_recorded_by": "pm@test.local"}


async def _quality_run_on_201_records(db, monkeypatch, *, snapshot_date, effective):
    from datetime import date

    from sqlalchemy import select

    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce import quality_rules as qr
    from app.tefca_registry.rce.quality_engine import run_quality_engine

    rows = make_rows(3, arc="9.99.777.201")
    for row, (zip_value, state) in zip(rows, [("20152", "VA"), ("20152", "DC"), ("20001", "VA")]):
        row["address_postalCode"], row["address_state"] = zip_value, state
    intake_id, _ = await seed_intake(db, rows, with_job=False)
    intake = await db.get(m.RceSourceIntake, intake_id)
    if snapshot_date:
        intake.source_metadata = {**(intake.source_metadata or {}),
                                  "snapshot_date": snapshot_date, **_AUDITED}
        await db.flush()
    monkeypatch.setattr(qr, "FMT_003_V1_1_EFFECTIVE",
                        date.fromisoformat(effective) if effective else None)

    summary = await run_quality_engine(db, intake_id, executed_by="test")
    db.expire_all()
    run_id = uuid.UUID(summary["run_id"])
    run_row = (await db.execute(
        select(m.RceIngestionRun.rule_config_hash, m.RceIngestionRun.rule_set_version,
               m.RceIngestionRun.assessment_metadata)
        .where(m.RceIngestionRun.id == run_id))).one()
    issues = (await db.execute(
        select(m.RceIssue.original_value, m.RceIssue.rule_version, m.RceIssue.severity,
               m.RceIssue.correction_authority)
        .where(m.RceIssue.run_id == run_id, m.RceIssue.rule_id == "FMT-003")
        .order_by(m.RceIssue.original_value))).all()
    history = dict((await db.execute(
        select(m.RceRuleExecutionHistory.rule_id, m.RceRuleExecutionHistory.rule_version)
        .where(m.RceRuleExecutionHistory.run_id == run_id))).all())
    return summary, run_row, [tuple(i) for i in issues], history


async def test_default_run_stores_1_0_0_and_main_s_hash(rolled_back_db, monkeypatch):
    summary, run_row, issues, history = await _quality_run_on_201_records(
        rolled_back_db, monkeypatch, snapshot_date="2026-12-02", effective=None)
    assert run_row.rule_config_hash == summary["rule_config_hash"] == _MAIN_HASH
    assert run_row.rule_set_version == "1.8.0"
    assert history["FMT-003"] == "1.0.0"
    assert issues == [("20001 / VA", "1.0.0", "MEDIUM", "HUMAN_REQUIRED"),
                      ("20152 / VA", "1.0.0", "MEDIUM", "HUMAN_REQUIRED")]
    assert "fmt_003" not in run_row.assessment_metadata


async def test_a_period_on_or_after_the_date_stores_1_1_0_in_all_four_places(
        rolled_back_db, monkeypatch):
    from app.tefca_registry.rce import quality_rules as qr

    summary, run_row, issues, history = await _quality_run_on_201_records(
        rolled_back_db, monkeypatch, snapshot_date="2026-12-02", effective="2026-12-01")
    assert run_row.rule_config_hash == summary["rule_config_hash"] == _V1_1_HASH
    assert run_row.rule_set_version == "1.8.0"
    assert history["FMT-003"] == "1.1.0"
    assert {k: v for k, v in history.items() if k != "FMT-003"} == {
        r.rule_id: r.version for r in qr.RULES if r.rule_id != "FMT-003"}
    assert issues == [("20001 / VA", "1.1.0", "MEDIUM", "HUMAN_REQUIRED"),
                      ("20152 / DC", "1.1.0", "MEDIUM", "HUMAN_REQUIRED")]
    block = run_row.assessment_metadata["fmt_003"]
    assert (block["version"], block["snapshot_date"], block["effective_date"]) == (
        "1.1.0", "2026-12-02", "2026-12-01")


@pytest.mark.parametrize("snapshot_date,reason", [
    ("2026-11-03", "snapshot_date_before_effective_date"),
    (None, "snapshot_date_absent"),
])
async def test_an_earlier_or_unknown_period_run_today_stores_1_0_0_and_the_reason(
        rolled_back_db, monkeypatch, snapshot_date, reason):
    summary, run_row, issues, history = await _quality_run_on_201_records(
        rolled_back_db, monkeypatch, snapshot_date=snapshot_date, effective="2026-12-01")
    assert run_row.rule_config_hash == summary["rule_config_hash"] == _MAIN_HASH
    assert history["FMT-003"] == "1.0.0"
    assert issues == [("20001 / VA", "1.0.0", "MEDIUM", "HUMAN_REQUIRED"),
                      ("20152 / VA", "1.0.0", "MEDIUM", "HUMAN_REQUIRED")]
    block = run_row.assessment_metadata["fmt_003"]
    assert (block["version"], block["reason"]) == ("1.0.0", reason)

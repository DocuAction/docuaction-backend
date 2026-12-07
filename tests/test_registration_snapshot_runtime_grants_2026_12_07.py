"""DIAGNOSTIC: can the runtime role write the delivery snapshot date at all?

Review finding (PR #285, CodeRabbit, `delivery_runner.py` 274-275):
`snapshot_date.record_snapshot_date` assigns `rce_source_intakes.source_metadata`,
for both the registration path (`_apply_registration_snapshot`) and the operator
route. Migration 20260828_area1_privilege_correction revokes table-level UPDATE
on `rce_source_intakes` from DB_APP_ROLE and grants back at most UPDATE(status).
If that holds, the write is refused under the documented grants, and the
registration path swallows the error and proceeds with no snapshot date.

Both tests are expected to FAIL today and are marked xfail(strict=True): CI
showing XFAIL confirms the finding against a database migrated by the owner
role, as the isolation-postgres job does. An XPASS (the write works) fails the
build, which would mean the finding is a false positive. When the owner chooses
a fix (a separate append-only table, or storing the date at intake creation),
remove the markers.

Synthetic data only. Skips without a database or without the role.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from rce_traceability_support import SYN, make_rows, rolled_back_db, seed_intake  # noqa: F401

pytestmark = pytest.mark.regression

APP_ROLE = "docuaction_app"
REASON = ("PR #285 review: runtime role has no UPDATE on rce_source_intakes.source_metadata; "
          "snapshot-date writes are refused under the documented grants (owner decision pending)")


async def _require_role(db):
    if not (await db.execute(text("select 1 from pg_roles where rolname = :r"), {"r": APP_ROLE})).first():
        pytest.skip(f"role {APP_ROLE} does not exist on this database")


@pytest.mark.xfail(strict=True, reason=REASON)
async def test_runtime_role_holds_update_on_source_metadata(rolled_back_db):
    db = rolled_back_db
    await _require_role(db)
    granted = (await db.execute(text(
        "select has_column_privilege(:r, 'rce_source_intakes', 'source_metadata', 'UPDATE')"),
        {"r": APP_ROLE})).scalar()
    assert granted is True


@pytest.mark.xfail(strict=True, raises=DBAPIError, reason=REASON)
async def test_runtime_role_can_write_the_snapshot_keys(rolled_back_db):
    db = rolled_back_db
    await _require_role(db)
    intake_id, _ = await seed_intake(db, make_rows(1), with_job=False)
    # Model DEV's baseline read access inside this rolled-back transaction, as the
    # other runtime-privilege suites do; only the UPDATE is under test.
    await db.execute(text(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{APP_ROLE}"'))
    await db.execute(text("SAVEPOINT s_snapshot_grant"))
    await db.execute(text(f'SET ROLE "{APP_ROLE}"'))
    try:
        # The statement the ORM emits for `intake.source_metadata = meta`.
        await db.execute(text(
            "update rce_source_intakes set source_metadata = cast(:m as jsonb) where id = :i"),
            {"m": json.dumps({"snapshot_date": "2026-11-30", "snapshot_date_basis": f"{SYN} basis"}),
             "i": intake_id})
    finally:
        # A refused statement aborts the transaction: roll back to the savepoint first.
        await db.execute(text("ROLLBACK TO SAVEPOINT s_snapshot_grant"))
        await db.execute(text("RESET ROLE"))

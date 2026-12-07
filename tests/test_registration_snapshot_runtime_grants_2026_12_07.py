"""The runtime role can record the delivery snapshot date, and nothing else, on an intake.

Review finding (PR #285, CodeRabbit, `delivery_runner.py` 269-275):

1. Permissions. `snapshot_date.record_snapshot_date` writes keys into
   `rce_source_intakes.source_metadata`, but 20260828_area1_privilege_correction left the
   runtime role no UPDATE on that table, so every write (operator route and registration
   path) was refused under the documented grants. Migration
   20261207_intake_snapshot_writer grants UPDATE(source_metadata) only, and a trigger
   refuses any change by the runtime role to keys other than the snapshot-date keys.
2. Atomicity. The worker read "is a date already recorded?" and then wrote the whole
   dict with no lock, so a concurrent operator write could be overwritten and its audit
   row could name a stale previous value. Both writers now take `snapshot_date.lock_intake`
   (SELECT ... FOR UPDATE, reloaded) before reading.

Runs in isolation-postgres: owner-migrated database, `docuaction_app` runtime role.
Synthetic data only. Skips without a database or without the role.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from rce_traceability_support import SYN, make_rows, rolled_back_db, seed_intake  # noqa: F401

pytestmark = pytest.mark.regression

APP_ROLE = "docuaction_app"
REVISION = "20261207_intake_snapshot_writer"


# ── No database: the migration and the writer agree on the keys ─────────────
def test_the_migration_allows_exactly_the_keys_the_writer_writes():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from app.tefca_registry.rce import snapshot_date as sd

    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    rev = scripts.get_revision(REVISION)
    assert rev.down_revision == "20261205_usps_call_quota"
    assert len(rev.revision) <= 32
    assert set(rev.module.SNAPSHOT_KEYS) == set(sd.WRITABLE_KEYS)
    assert scripts.get_heads() == [REVISION]


# ── Database: grants and trigger, as the runtime role ────────────────────────
async def _require_role(db):
    if not (await db.execute(text("select 1 from pg_roles where rolname = :r"), {"r": APP_ROLE})).first():
        pytest.skip(f"role {APP_ROLE} does not exist on this database")


async def _as_runtime(db):
    await _require_role(db)
    # Model DEV's baseline read access inside this rolled-back transaction, as the
    # other runtime-privilege suites do; only the UPDATE path is under test.
    await db.execute(text(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{APP_ROLE}"'))
    # The audit row the writer adds: the runtime role's INSERT on the registry audit
    # log comes from the environment baseline, not from this chain (none of its
    # migrations grants it), so it is modelled here the same way.
    await db.execute(text(f'GRANT INSERT ON tefca_reg_audit_log TO "{APP_ROLE}"'))
    await db.execute(text(f'SET ROLE "{APP_ROLE}"'))


async def _attempt(db, sql: str, params: dict, *, role: str | None = APP_ROLE):
    """Run `sql` (as `role`) in a savepoint; return None on success or the error text."""
    await db.execute(text("SAVEPOINT s_grant"))
    if role:
        await db.execute(text(f'SET ROLE "{role}"'))
    try:
        await db.execute(text(sql), params)
        await db.execute(text("RELEASE SAVEPOINT s_grant"))
        return None
    except DBAPIError as exc:
        await db.execute(text("ROLLBACK TO SAVEPOINT s_grant"))
        return str(exc)
    finally:
        await db.execute(text("RESET ROLE"))


SNAPSHOT = {"snapshot_date": "2026-11-30", "snapshot_date_basis": f"{SYN} transmittal note",
            "snapshot_date_recorded_by": SYN, "snapshot_date_recorded_at": "2026-12-07T00:00:00+00:00"}


async def test_the_runtime_role_holds_update_on_source_metadata_only(rolled_back_db):
    db = rolled_back_db
    await _require_role(db)
    for column, expected in (("source_metadata", True), ("delivery_label", False),
                             ("received_at", False), ("sha256", False)):
        granted = (await db.execute(text(
            "select has_column_privilege(:r, 'rce_source_intakes', :c, 'UPDATE')"),
            {"r": APP_ROLE, "c": column})).scalar()
        assert granted is expected, column


async def test_the_runtime_role_can_write_the_snapshot_keys(rolled_back_db):
    db = rolled_back_db
    await _require_role(db)
    intake_id, _ = await seed_intake(db, make_rows(1), with_job=False)
    await db.execute(text(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{APP_ROLE}"'))
    error = await _attempt(db, "update rce_source_intakes set source_metadata = "
                               "source_metadata || cast(:m as jsonb) where id = :i",
                           {"m": json.dumps(SNAPSHOT), "i": intake_id})
    assert error is None, error
    stored = (await db.execute(text("select source_metadata from rce_source_intakes where id = :i"),
                               {"i": intake_id})).scalar()
    assert stored["snapshot_date"] == "2026-11-30" and stored["origin"] == "synthetic test fixture"


@pytest.mark.parametrize("sql", [
    # change an existing non-snapshot key
    "update rce_source_intakes set source_metadata = jsonb_set(source_metadata, '{origin}', '\"edited\"') "
    "where id = :i",
    # add a key that is not a snapshot key
    "update rce_source_intakes set source_metadata = source_metadata || '{\"durable_original\": \"x\"}' "
    "where id = :i",
    # remove the receipt evidence
    "update rce_source_intakes set source_metadata = '{}'::jsonb where id = :i",
    # any other column
    "update rce_source_intakes set delivery_label = 'edited' where id = :i",
], ids=["change-other-key", "add-other-key", "wipe", "other-column"])
async def test_the_runtime_role_cannot_change_anything_else(rolled_back_db, sql):
    db = rolled_back_db
    await _require_role(db)
    intake_id, _ = await seed_intake(db, make_rows(1), with_job=False)
    await db.execute(text(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{APP_ROLE}"'))
    error = await _attempt(db, sql, {"i": intake_id})
    assert error and ("permission denied" in error or "may change only the snapshot-date keys" in error)


async def test_the_real_writer_records_the_date_as_the_runtime_role(rolled_back_db):
    from app.tefca_registry.rce import snapshot_date as sd

    db = rolled_back_db
    intake_id, _ = await seed_intake(db, make_rows(1), with_job=False)
    await db.execute(text("update rce_source_intakes set received_at = :r where id = :i"),
                     {"r": datetime.utcnow(), "i": intake_id})
    await _as_runtime(db)
    try:
        intake = await sd.lock_intake(db, intake_id)
        sd.record_snapshot_date(db, intake, snapshot_date=date.today() - timedelta(days=3),
                                basis=f"{SYN} publisher transmittal", user=SimpleNamespace(
                                    id=None, email=f"{SYN}-operator", role="program_manager"))
        await db.flush()
    finally:
        await db.execute(text("RESET ROLE"))
    stored = (await db.execute(text("select source_metadata from rce_source_intakes where id = :i"),
                               {"i": intake_id})).scalar()
    assert stored[sd.SNAPSHOT_DATE_KEY] == (date.today() - timedelta(days=3)).isoformat()
    assert stored["origin"] == "synthetic test fixture"


# ── Two connections: the lock serializes the two writers ──────────────────────
async def test_the_existing_snapshot_check_is_serialized(db_required):
    """Writer A (as the runtime role) holds the intake lock; writer B cannot take it
    (NOWAIT refuses), and once A commits, B reloads and sees A's value."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core.database import _normalize_url
    from app.tefca_registry.rce import models as m
    from app.tefca_registry.rce import snapshot_date as sd

    engine = create_async_engine(_normalize_url(os.environ["DATABASE_URL"]), poolclass=NullPool)
    intake_id = uuid.uuid4()
    try:
        async with AsyncSession(engine, expire_on_commit=False) as setup:
            if not (await setup.execute(text("select 1 from pg_roles where rolname = :r"),
                                        {"r": APP_ROLE})).first():
                pytest.skip(f"role {APP_ROLE} does not exist on this database")
            await setup.execute(text(f'GRANT SELECT ON rce_source_intakes TO "{APP_ROLE}"'))
            setup.add(m.RceSourceIntake(
                id=intake_id, delivery_label=f"{SYN}-LOCK", original_filename="synthetic.csv",
                storage_path="(synthetic)", sha256="b" * 64, file_size_bytes=1, delimiter="|",
                encoding="utf-8", line_terminator="CRLF", headers=["id"], schema_fingerprint="x",
                record_count=0, received_at=datetime.utcnow(), received_by=SYN, status="PARSED",
                source_metadata={"origin": "synthetic lock test"}))
            await setup.commit()

        async with AsyncSession(engine, expire_on_commit=False) as a, \
                AsyncSession(engine, expire_on_commit=False) as b:
            await a.execute(text(f'SET ROLE "{APP_ROLE}"'))
            held = await sd.lock_intake(a, intake_id)
            assert sd.SNAPSHOT_DATE_KEY not in (held.source_metadata or {})

            with pytest.raises(DBAPIError) as refused:
                await b.execute(text("select id from rce_source_intakes where id = :i for update nowait"),
                                {"i": intake_id})
            assert "could not obtain lock" in str(refused.value)
            await b.rollback()

            held.source_metadata = {**(held.source_metadata or {}), **SNAPSHOT}
            await a.commit()
            await a.execute(text("RESET ROLE"))

            seen = await sd.lock_intake(b, intake_id)
            assert seen.source_metadata[sd.SNAPSHOT_DATE_KEY] == "2026-11-30"
            await b.rollback()
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup.execute(text("delete from rce_source_intakes where id = :i"), {"i": intake_id})
            await cleanup.commit()
        await engine.dispose()

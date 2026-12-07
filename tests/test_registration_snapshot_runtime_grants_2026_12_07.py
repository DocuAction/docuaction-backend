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
    assert error and ("permission denied" in error or "only the snapshot-date keys may be changed" in error)


async def test_a_login_inheriting_the_runtime_role_is_held_to_the_snapshot_keys(rolled_back_db):
    """Review (Codex, #299): a login that inherits the runtime role's column grant has
    current_user = its own name; a trigger keyed on the runtime role's name let it
    overwrite receipt evidence. The role is created inside the rolled-back transaction."""
    db = rolled_back_db
    await _require_role(db)
    intake_id, _ = await seed_intake(db, make_rows(1), with_job=False)
    await db.execute(text(f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{APP_ROLE}"'))
    member = f"synthetic_member_{uuid.uuid4().hex[:8]}"
    await db.execute(text(f'CREATE ROLE "{member}" INHERIT IN ROLE "{APP_ROLE}"'))
    wipe = "update rce_source_intakes set source_metadata = '{}'::jsonb where id = :i"
    error = await _attempt(db, wipe, {"i": intake_id}, role=member)
    assert error and "only the snapshot-date keys may be changed" in error
    ok = await _attempt(db, "update rce_source_intakes set source_metadata = "
                            "source_metadata || cast(:m as jsonb) where id = :i",
                        {"m": json.dumps(SNAPSHOT), "i": intake_id}, role=member)
    assert ok is None, ok


async def test_downgrade_revokes_from_the_actual_grantee_not_the_current_setting(rolled_back_db):
    """Review (Codex, #299): if DB_APP_ROLE changed between upgrade and downgrade, a
    revoke keyed on the setting left the original grantee with an unguarded grant.
    The downgrade SQL is run inside the rolled-back transaction (DDL is transactional)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    db = rolled_back_db
    await _require_role(db)
    module = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(REVISION).module
    other = f"synthetic_grantee_{uuid.uuid4().hex[:8]}"
    await db.execute(text(f'CREATE ROLE "{other}"'))
    await db.execute(text(f'GRANT UPDATE (source_metadata) ON rce_source_intakes TO "{other}"'))
    await db.execute(text(module.REVOKE_ALL_COLUMN_GRANTS_SQL))
    for role in (APP_ROLE, other):
        held = (await db.execute(text(
            "select has_column_privilege(:r, 'rce_source_intakes', 'source_metadata', 'UPDATE')"),
            {"r": role})).scalar()
        assert held is False, role


async def test_the_real_writer_records_the_date_as_the_runtime_role(rolled_back_db):
    from app.tefca_registry.rce import snapshot_date as sd

    db = rolled_back_db
    intake_id, _ = await seed_intake(db, make_rows(1), with_job=False)
    await db.execute(text("update rce_source_intakes set received_at = :r where id = :i"),
                     {"r": datetime.utcnow(), "i": intake_id})
    await _as_runtime(db)
    try:
        intake = await sd.lock_intake(db, intake_id, via="operator route")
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
    had_select = None
    try:
        async with AsyncSession(engine, expire_on_commit=False) as setup:
            if not (await setup.execute(text("select 1 from pg_roles where rolname = :r"),
                                        {"r": APP_ROLE})).first():
                pytest.skip(f"role {APP_ROLE} does not exist on this database")
            had_select = (await setup.execute(text(
                "select has_table_privilege(:r, 'rce_source_intakes', 'SELECT')"), {"r": APP_ROLE})).scalar()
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
            held = await sd.lock_intake(a, intake_id, via="operator route")
            assert sd.SNAPSHOT_DATE_KEY not in (held.source_metadata or {})

            with pytest.raises(DBAPIError) as refused:
                await b.execute(text("select id from rce_source_intakes where id = :i for update nowait"),
                                {"i": intake_id})
            assert "could not obtain lock" in str(refused.value)
            await b.rollback()

            held.source_metadata = {**(held.source_metadata or {}), **SNAPSHOT}
            await a.commit()
            await a.execute(text("RESET ROLE"))

            seen = await sd.lock_intake(b, intake_id, via="operator route")
            assert seen.source_metadata[sd.SNAPSHOT_DATE_KEY] == "2026-11-30"
            await b.rollback()
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup.execute(text("delete from rce_source_intakes where id = :i"), {"i": intake_id})
            if had_select is False:  # leave the role's privileges exactly as found
                await cleanup.execute(text(f'REVOKE SELECT ON rce_source_intakes FROM "{APP_ROLE}"'))
            await cleanup.commit()
        await engine.dispose()


# ── No database: deleted between lookup and lock is a 404, not a 500 ────────
def test_an_intake_deleted_before_the_lock_is_a_404():
    """Review (Codex, #299): `lock_intake` returns None when the row vanished after
    the first lookup; the route must answer 404 instead of handing None on."""
    import asyncio

    from fastapi import HTTPException

    from app.tefca_registry.rce import delivery_routes as routes

    class _Db:
        def __init__(self):
            self.calls = []

        async def get(self, model, key, **options):
            self.calls.append(options)
            return SimpleNamespace(id=key, source_metadata={}) if not options else None

    db = _Db()
    request = SimpleNamespace(client=None)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(routes.delivery_snapshot_date_route(
            str(uuid.uuid4()), request, snapshot_date="2026-11-30",
            basis=f"{SYN} transmittal note", db=db, user=SimpleNamespace(id=None, email=SYN)))
    assert refused.value.status_code == 404
    assert db.calls == [{}, {"with_for_update": True, "populate_existing": True}]


# ── Review (#299, second round) ──────────────────────────────────────────────
async def test_the_guard_function_pins_search_path_to_pg_catalog(rolled_back_db):
    config = (await rolled_back_db.execute(text(
        "select proconfig from pg_proc where proname = 'rce_source_intakes_runtime_metadata_guard'"))).scalar()
    assert config == ["search_path=pg_catalog"]


async def test_the_upgrade_refuses_when_the_runtime_role_owns_the_table(rolled_back_db):
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    db = rolled_back_db
    module = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(REVISION).module
    owner = (await db.execute(text(
        "select pg_get_userbyid(relowner) from pg_class where oid = 'rce_source_intakes'::regclass"))).scalar()
    await db.execute(text("SAVEPOINT s_owner"))
    with pytest.raises(DBAPIError) as refused:
        await db.execute(text(module._refuse_if_app_role_owns_sql(owner)))
    assert "REFUSED: runtime role" in str(refused.value)
    await db.execute(text("ROLLBACK TO SAVEPOINT s_owner"))
    await _require_role(db)
    await db.execute(text(module._refuse_if_app_role_owns_sql(APP_ROLE)))  # not an owner: passes


async def test_downgrade_revokes_public_and_other_grantor_grants(rolled_back_db):
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    db = rolled_back_db
    await _require_role(db)
    module = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(REVISION).module
    middle = f"synthetic_grantor_{uuid.uuid4().hex[:8]}"
    leaf = f"synthetic_leaf_{uuid.uuid4().hex[:8]}"
    await db.execute(text(f'CREATE ROLE "{middle}"'))
    await db.execute(text(f'CREATE ROLE "{leaf}"'))
    await db.execute(text("GRANT UPDATE (source_metadata) ON rce_source_intakes TO PUBLIC"))
    await db.execute(text(f'GRANT UPDATE (source_metadata) ON rce_source_intakes TO "{middle}" WITH GRANT OPTION'))
    await db.execute(text(f'SET ROLE "{middle}"'))
    await db.execute(text(f'GRANT UPDATE (source_metadata) ON rce_source_intakes TO "{leaf}"'))
    await db.execute(text("RESET ROLE"))
    await db.execute(text(module.REVOKE_ALL_COLUMN_GRANTS_SQL))
    left = (await db.execute(text(
        "select count(*) from pg_attribute a cross join lateral aclexplode(a.attacl) acl "
        "where a.attrelid = 'rce_source_intakes'::regclass and a.attname = 'source_metadata' "
        "and acl.privilege_type = 'UPDATE' "
        "and acl.grantee <> (select relowner from pg_class where oid = 'rce_source_intakes'::regclass)"))).scalar()
    assert left == 0


async def test_a_snapshot_write_logs_a_justified_mutation(rolled_back_db):
    from app.tefca_registry.rce import snapshot_date as sd

    db = rolled_back_db
    intake_id, _ = await seed_intake(db, make_rows(1), with_job=False)
    await db.execute(text("update rce_source_intakes set received_at = :r where id = :i"),
                     {"r": datetime.utcnow(), "i": intake_id})
    intake = await sd.lock_intake(db, intake_id, via="operator route")
    sd.record_snapshot_date(db, intake, snapshot_date=date.today() - timedelta(days=2),
                            basis=f"{SYN} publisher transmittal",
                            user=SimpleNamespace(id=None, email=f"{SYN}-operator", role="program_manager"))
    await db.flush()
    justification = (await db.execute(text(
        "select justification from area1_mutation_log where table_name = 'rce_source_intakes' "
        "and row_id = :i order by id desc limit 1"), {"i": intake_id})).scalar()
    assert justification == sd.JUSTIFICATION.format(via="operator route")

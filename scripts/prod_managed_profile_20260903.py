"""Managed migration profile for a database at 20260903_delivery_grants.

Second profile of the managed path in prod_legacy_convergence.py (whose
20260829_report_artifacts profile is unchanged). Same shape and same rules:
fail-closed gate, exact start revision, owner-run preparation, migration-identity
run of the reviewed chain, proven no-op re-run, owner-run finalize. The chain
writes alembic_version itself; nothing here writes it.

Starting ownership model: docuaction_app owns the application tables;
docuaction_owner owns the five Area-1 tables and alembic_version.

Steps, in order:

  0. A DBA applies docs/SOD_DB_OWNERSHIP_PREREQUISITE.sql by hand. This script
     never performs that move; every gate refuses until it is in place.
  1. --managed-prepare   (owner-run)  Requires --restore-point, the UTC time to
     restore to if the run cannot be completed. Temporary ownership of the six
     tables the chain alters or backfills (the application keeps
     SELECT/INSERT/UPDATE/DELETE), REFERENCES for the new foreign keys, schema
     privileges and one temporary INSERT used by the provenance backfill. What was
     not already granted is recorded in the database, with the restore point.
  2. --managed-migrate   (migration identity)  Gate, identity proof, chain to
     head, every model table created by the chain itself, second upgrade no-op.
     --managed-resume    (migration identity)  Only from the two revisions where
     the chain commits before a concurrent index build; --expected-current must
     name the one the database is at.
  3. --finalize          (owner-run)  Refuses unless the database is at head.
     Returns ownership, removes exactly what step 1 added and verifies the runtime
     privileges, in one transaction. Safe to run again.
     --abort-prepare     (owner-run)  Only while the database is still at the
     start revision: undoes step 1.

Without the matching --i-understand-* flag every step only reports. Each writing
step holds one database-wide advisory lock, so two steps cannot run at once.

Between steps 1 and 3 the application must not be restarted or redeployed. A
start with startup schema mutation enabled would try to ALTER a table it does not
own at that moment, and a new build cannot use the new tables before step 3.

If the chain stops part-way it is either still at the start revision (abort, or
fix and migrate again) or at one of the two resume revisions (fix and resume, or
restore to the recorded restore point). Nothing downgrades or stamps.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import sys

import sqlalchemy as sa
from sqlalchemy import text

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prod_legacy_convergence as conv  # noqa: E402

OWNER_ROLE = conv.OWNER_ROLE
APP_ROLE = conv.APP_ROLE
START_REVISION = "20260903_delivery_grants"

#: Application-owned tables a pending revision ALTERs, declares a foreign key to
#: with a backfill, or updates. Owned by docuaction_owner only between PREPARE
#: and FINALIZE (or ABORT).
CHAIN_ALTERS = (
    "rce_curated_records", "tefca_reg_entities", "tefca_entity_contacts",   # 20260915 widens names
    "rce_issues",                                                           # 20260918 adds columns
    "report_export_jobs",                                                   # 20261001 adds columns, index
    "review_records",                                                       # foreign keys; 20261030 backfill
)
#: Application-owned tables that only receive a foreign key.
CHAIN_REFERENCES = ("audit_logs", "tefca_entity_versions", "tefca_entity_relationships")
#: 20261030 writes one audit row per backfilled review. Removed by FINALIZE/ABORT.
TEMPORARY_INSERT_TABLE = "tefca_reg_audit_log"
#: Tables that already exist at the start revision although the older profile creates them.
PRESENT_AT_START = frozenset({"report_export_jobs", "rce_delivery_jobs"})
CHAIN_CREATES = conv.MANAGED_CHAIN_CREATES - PRESENT_AT_START
CHAIN_CREATES_VIEWS = ("rce_current_dispositions", "arc_current_stale")
OWNER_OWNED_AT_START = (conv.MANAGED_AREA1_PRESENT | {"rce_delivery_jobs", "alembic_version"}
                        | conv.MANAGED_SOD_PREREQUISITE_TABLES)
#: Columns the pending chain adds to tables that already exist. All must be absent.
PENDING_COLUMNS = {
    "rce_issues": ("correlation_id", "build_sha", "before_state", "after_state"),
    "report_export_jobs": ("report_type", "request_parameters"),
    "rce_rule_execution_history": ("requires_hash", "scope", "coverage"),
    "rce_ingestion_runs": ("assessment_metadata",),
}
#: What the application already holds on the owner-owned tables. The chain does not grant all of it
#: (20260828 covers two of the Area-1 tables only), so it is a precondition, checked before any write.
RUNTIME_AT_START = {**{t: ("SELECT", "INSERT") for t in sorted(conv.MANAGED_AREA1_PRESENT)},
                    "rce_delivery_jobs": ("SELECT", "INSERT", "UPDATE")}
SOD_TABLE = "review_decision_events"
SOD_FUNCTION = "review_event_enforce_sod"
#: Bounds every lock wait of the chain, so it fails instead of queueing behind the application. This also
#: bounds the waits of a concurrent index build for older transactions; such a failure is resumable.
DEFAULT_LOCK_TIMEOUT = "60s"
#: The revisions the chain can be left at after committing: the ones before each concurrent index build.
RESUME_REVISIONS = ("20261008_record_check_results", "20261030_default_routing_prov")
RECORD_PROFILE = "managed-20260903"
#: Held by every writing step. Without it an ABORT started while the first chain segment is still uncommitted
#: would still read the start revision and take ownership back underneath the migration.
LOCK_KEY = "docuaction.managed_migration"
_TRY_LOCK = text("select pg_try_advisory_lock(hashtext(:key))")
_LOCK_HELD = text("select count(*) from pg_locks where locktype = 'advisory' and pid = pg_backend_pid() and granted")

assert not set(CHAIN_ALTERS) & conv.AREA1_OWNER_TABLES, "Area-1 tables are never re-owned or re-granted here"
assert not set(CHAIN_REFERENCES) & (set(CHAIN_ALTERS) | conv.AREA1_OWNER_TABLES)
assert TEMPORARY_INSERT_TABLE not in set(CHAIN_ALTERS) | conv.AREA1_OWNER_TABLES

#: Every statement the owner-run steps execute, written out in full: what is reviewed is what runs.
_TO_OWNER = {
    "rce_curated_records": text("ALTER TABLE public.rce_curated_records OWNER TO docuaction_owner"),
    "tefca_reg_entities": text("ALTER TABLE public.tefca_reg_entities OWNER TO docuaction_owner"),
    "tefca_entity_contacts": text("ALTER TABLE public.tefca_entity_contacts OWNER TO docuaction_owner"),
    "rce_issues": text("ALTER TABLE public.rce_issues OWNER TO docuaction_owner"),
    "report_export_jobs": text("ALTER TABLE public.report_export_jobs OWNER TO docuaction_owner"),
    "review_records": text("ALTER TABLE public.review_records OWNER TO docuaction_owner"),
}
_APP_DML = {
    "rce_curated_records": text("GRANT SELECT, INSERT, UPDATE, DELETE ON public.rce_curated_records TO docuaction_app"),
    "tefca_reg_entities": text("GRANT SELECT, INSERT, UPDATE, DELETE ON public.tefca_reg_entities TO docuaction_app"),
    "tefca_entity_contacts": text("GRANT SELECT, INSERT, UPDATE, DELETE ON public.tefca_entity_contacts TO docuaction_app"),
    "rce_issues": text("GRANT SELECT, INSERT, UPDATE, DELETE ON public.rce_issues TO docuaction_app"),
    "report_export_jobs": text("GRANT SELECT, INSERT, UPDATE, DELETE ON public.report_export_jobs TO docuaction_app"),
    "review_records": text("GRANT SELECT, INSERT, UPDATE, DELETE ON public.review_records TO docuaction_app"),
}
_TO_APP = {
    "rce_curated_records": text("ALTER TABLE public.rce_curated_records OWNER TO docuaction_app"),
    "tefca_reg_entities": text("ALTER TABLE public.tefca_reg_entities OWNER TO docuaction_app"),
    "tefca_entity_contacts": text("ALTER TABLE public.tefca_entity_contacts OWNER TO docuaction_app"),
    "rce_issues": text("ALTER TABLE public.rce_issues OWNER TO docuaction_app"),
    "report_export_jobs": text("ALTER TABLE public.report_export_jobs OWNER TO docuaction_app"),
    "review_records": text("ALTER TABLE public.review_records OWNER TO docuaction_app"),
}
#: key -> (kind, object, privilege, grant, revoke). Granted only when absent; only those are revoked later.
_TEMPORARY_GRANTS = {
    "schema:USAGE": (
        "schema", "public", "USAGE",
        text("GRANT USAGE ON SCHEMA public TO docuaction_owner"),
        text("REVOKE USAGE ON SCHEMA public FROM docuaction_owner")),
    "schema:CREATE": (
        "schema", "public", "CREATE",
        text("GRANT CREATE ON SCHEMA public TO docuaction_owner"),
        text("REVOKE CREATE ON SCHEMA public FROM docuaction_owner")),
    "references:audit_logs": (
        "table", "audit_logs", "REFERENCES",
        text("GRANT REFERENCES ON public.audit_logs TO docuaction_owner"),
        text("REVOKE REFERENCES ON public.audit_logs FROM docuaction_owner")),
    "references:tefca_entity_versions": (
        "table", "tefca_entity_versions", "REFERENCES",
        text("GRANT REFERENCES ON public.tefca_entity_versions TO docuaction_owner"),
        text("REVOKE REFERENCES ON public.tefca_entity_versions FROM docuaction_owner")),
    "references:tefca_entity_relationships": (
        "table", "tefca_entity_relationships", "REFERENCES",
        text("GRANT REFERENCES ON public.tefca_entity_relationships TO docuaction_owner"),
        text("REVOKE REFERENCES ON public.tefca_entity_relationships FROM docuaction_owner")),
    "insert:tefca_reg_audit_log": (
        "table", "tefca_reg_audit_log", "INSERT",
        text("GRANT INSERT ON public.tefca_reg_audit_log TO docuaction_owner"),
        text("REVOKE INSERT ON public.tefca_reg_audit_log FROM docuaction_owner")),
}
_SCHEMA_GRANT_HELD = text(
    "select exists(select 1 from pg_namespace n cross join lateral aclexplode(n.nspacl) a "
    "where n.nspname = :o and a.grantee = to_regrole('docuaction_owner') and a.privilege_type = :p)")
_TABLE_GRANT_HELD = text(
    "select exists(select 1 from pg_class c cross join lateral aclexplode(c.relacl) a "
    "where c.oid = to_regclass('public.' || :o) and a.grantee = to_regrole('docuaction_owner') "
    "and a.privilege_type = :p)")
#: The record of PREPARE lives in the comment of alembic_version, so it travels with the database.
_READ_RECORD = text("select obj_description(to_regclass('public.alembic_version'), 'pg_class')")
_STAGE_RECORD = text("select set_config('managed_profile.record', :record, true)")
_STORE_RECORD = text(
    "DO $$ BEGIN EXECUTE format('COMMENT ON TABLE public.alembic_version IS %L', "
    "current_setting('managed_profile.record')); END $$")
assert (OWNER_ROLE, APP_ROLE) == ("docuaction_owner", "docuaction_app"), "the statements above name the roles"
assert set(_TO_OWNER) == set(_APP_DML) == set(_TO_APP) == set(CHAIN_ALTERS)


def _refuse(message):
    raise SystemExit("REFUSED (managed gate 20260903): " + message)


@contextlib.contextmanager
def step_lock(sync_url):
    """One writing step at a time. A separate idle autocommit session: it blocks no concurrent index build."""
    engine = sa.create_engine(sync_url, isolation_level="AUTOCOMMIT", connect_args={
        "keepalives": 1, "keepalives_idle": 60, "keepalives_interval": 30, "keepalives_count": 5})
    try:
        with engine.connect() as conn:
            if not conn.execute(_TRY_LOCK, {"key": LOCK_KEY}).scalar():
                _refuse("another migration step holds the lock on this database; wait for it to end. Nothing was done.")
            yield
            try:
                held = conn.execute(_LOCK_HELD).scalar()
            except sa.exc.SQLAlchemyError:
                held = 0
            if not held:
                raise SystemExit("FAILED: the step ran, but its lock session was lost before it ended. Confirm that "
                                 "no other step ran, then check the revision before continuing.")
    finally:
        engine.dispose()


def _script_directory():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    return ScriptDirectory.from_config(Config("alembic.ini"))


def _versions(conn):
    if "alembic_version" not in conv._existing_tables(conn):
        _refuse("alembic_version is ABSENT - this is not the already-managed database.")
    return conn.execute(text("select version_num from alembic_version")).scalars().all()


def _columns(conn, table):
    """From the catalog, so the answer does not depend on the caller's privileges."""
    return set(conn.execute(text(
        "select attname from pg_attribute where attrelid = to_regclass(:t) and attnum > 0 and not attisdropped"),
        {"t": f"public.{table}"}).scalars())


def _has_privilege(conn, role, table, privilege):
    return conn.execute(text("select has_table_privilege(:r, to_regclass(:t), :p)"),
                        {"r": role, "t": f"public.{table}", "p": privilege}).scalar()


def _owners(conn):
    return dict(conn.execute(text(
        "select relname, relowner::regrole::text from pg_class where relkind='r' "
        "and relnamespace='public'::regnamespace")).all())


def _check_sod_prerequisite(conn, owners):
    runbook = "apply docs/SOD_DB_OWNERSHIP_PREREQUISITE.sql (DBA step) first"
    if owners.get(SOD_TABLE) != OWNER_ROLE:
        _refuse(f"{SOD_TABLE} is owned by {owners.get(SOD_TABLE)}, not {OWNER_ROLE} - {runbook}.")
    function_owners = conn.execute(text(
        "select proowner::regrole::text from pg_proc where pronamespace='public'::regnamespace "
        "and proname = :n"), {"n": SOD_FUNCTION}).scalars().all()
    if function_owners != [OWNER_ROLE]:
        _refuse(f"function {SOD_FUNCTION} owner(s) {function_owners}, expected [{OWNER_ROLE}] - {runbook}.")
    held = [p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
            if _has_privilege(conn, APP_ROLE, SOD_TABLE, p)]
    if held != ["SELECT", "INSERT"]:
        _refuse(f"{APP_ROLE} holds {held} on {SOD_TABLE}, expected exactly SELECT and INSERT - {runbook}.")


def read_record(conn):
    """The PREPARE record, or None. Any other comment there is refused rather than overwritten."""
    raw = conn.execute(_READ_RECORD).scalar()
    if not raw:
        return None
    try:
        record = json.loads(raw)
        valid = (record["profile"] == RECORD_PROFILE and set(record["added"]) <= set(_TEMPORARY_GRANTS)
                 and bool(record["restore_point"]))
    except (ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        _refuse("alembic_version carries a comment that is not a PREPARE record of this profile.")
    return record


def _write_record(conn, record):
    conn.execute(_STAGE_RECORD, {"record": json.dumps(record, sort_keys=True) if record else ""})
    conn.execute(_STORE_RECORD)


def parse_restore_point(value):
    """A UTC time in the last 24 hours, e.g. 2026-01-31T02:00:00Z."""
    try:
        moment = datetime.datetime.fromisoformat((value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        moment = None
    if moment is None or moment.tzinfo is None:
        _refuse("--restore-point must be an ISO 8601 UTC time such as 2026-01-31T02:00:00Z.")
    age = datetime.datetime.now(datetime.timezone.utc) - moment
    if not datetime.timedelta(minutes=-5) <= age <= datetime.timedelta(hours=24):
        _refuse(f"--restore-point {value} is not within the last 24 hours.")
    return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_roles(conn):
    for role, login in ((APP_ROLE, True), (OWNER_ROLE, False)):
        attrs = conv._role_attrs(conn, role)
        if attrs is None:
            _refuse(f"role {role} is absent (this path never creates roles).")
        if attrs[0] is not login or any(attrs[1:]):
            _refuse(f"role {role} attributes {tuple(attrs)} differ from the certified least-privilege model.")
    if conn.execute(text("select pg_has_role(:a,:o,'MEMBER') or pg_has_role(:o,:a,'MEMBER')"),
                    {"a": APP_ROLE, "o": OWNER_ROLE}).scalar():
        _refuse(f"prohibited cross-membership between {APP_ROLE} and {OWNER_ROLE}.")


def _check_ownership_and_defaults(conn):
    owners = _owners(conn)
    foreign = sorted(t for t, o in owners.items() if o not in (APP_ROLE, OWNER_ROLE))
    if foreign:
        _refuse(f"{len(foreign)} table(s) owned by neither {APP_ROLE} nor {OWNER_ROLE}: {foreign[:8]}")
    _check_sod_prerequisite(conn, owners)
    if conn.execute(text(
            "select count(*) from pg_default_acl where defaclobjtype = 'r' "
            "and defaclrole = to_regrole(:o)"), {"o": OWNER_ROLE}).scalar():
        _refuse(f"default table privileges exist for objects created by {OWNER_ROLE}; they would widen the "
                "grants of the tables the chain creates.")
    return owners


def _check_prepared(conn, owners):
    """What PREPARE must have put in place, including its record."""
    not_moved = sorted(t for t in CHAIN_ALTERS if owners.get(t) != OWNER_ROLE)
    if not_moved:
        _refuse(f"{not_moved} not yet owned by {OWNER_ROLE} - run --managed-prepare first.")
    for privilege in ("USAGE", "CREATE"):
        if not conn.execute(text("select has_schema_privilege(:r,'public',:p)"),
                            {"r": OWNER_ROLE, "p": privilege}).scalar():
            _refuse(f"{OWNER_ROLE} lacks {privilege} on schema public - run --managed-prepare first.")
    for table in CHAIN_REFERENCES:
        if not _has_privilege(conn, OWNER_ROLE, table, "REFERENCES"):
            _refuse(f"{OWNER_ROLE} lacks REFERENCES on {table} - run --managed-prepare first.")
    if not _has_privilege(conn, OWNER_ROLE, TEMPORARY_INSERT_TABLE, "INSERT"):
        _refuse(f"{OWNER_ROLE} lacks INSERT on {TEMPORARY_INSERT_TABLE} - run --managed-prepare first.")
    for table in CHAIN_ALTERS:
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            if not _has_privilege(conn, APP_ROLE, table, privilege):
                _refuse(f"{APP_ROLE} lacks {privilege} on {table}; the application would break during "
                        "the window - run --managed-prepare first.")
    if read_record(conn) is None:
        _refuse("no PREPARE record with a restore point - run --managed-prepare first.")


def resume_gate(conn, expected_current):
    """Fail-closed gate for continuing a chain that stopped after committing. Read-only."""
    if expected_current not in RESUME_REVISIONS:
        _refuse(f"resume is only possible from {list(RESUME_REVISIONS)}, not {expected_current!r}.")
    rows = _versions(conn)
    if rows != [expected_current]:
        _refuse(f"alembic_version={rows} but --expected-current is {expected_current!r}.")
    script = _script_directory()
    heads = script.get_heads()
    if len(heads) != 1:
        _refuse(f"repository has {len(heads)} heads: {heads}")
    lineage = [r.revision for r in script.iterate_revisions(heads[0], None)]
    pending = list(reversed(lineage[:lineage.index(expected_current)]))
    _check_roles(conn)
    owners = _check_ownership_and_defaults(conn)
    owner_owned = {t for t, o in owners.items() if o == OWNER_ROLE}
    unexpected = sorted(owner_owned - OWNER_OWNED_AT_START - set(CHAIN_ALTERS) - CHAIN_CREATES)
    if unexpected or not OWNER_OWNED_AT_START <= owner_owned:
        _refuse(f"{OWNER_ROLE} ownership differs from a stopped run: unexpected={unexpected}, "
                f"missing={sorted(OWNER_OWNED_AT_START - owner_owned)}")
    _check_prepared(conn, owners)
    return {"current": expected_current, "head": heads[0], "pending": pending}


def gate(conn, after_prepare=False):
    """Fail-closed precondition gate. Read-only."""
    # 1. lineage: exactly one row, exactly the start revision, strictly behind one head.
    rows = _versions(conn)
    if len(rows) != 1:
        _refuse(f"alembic_version holds {len(rows)} rows; expected exactly one.")
    script = _script_directory()
    heads = script.get_heads()
    if len(heads) != 1:
        _refuse(f"repository has {len(heads)} heads: {heads}")
    lineage = [r.revision for r in script.iterate_revisions(heads[0], None)]
    current = rows[0]
    if current == heads[0]:
        _refuse("database is already at head - nothing to migrate.")
    if current != START_REVISION:
        where = ""
        if current in lineage:
            where = (" - the database is AHEAD of the start revision (partial run or different history)."
                     if lineage.index(current) < lineage.index(START_REVISION)
                     else " - the database is BEHIND the start revision.")
        _refuse(f"alembic_version={current!r} but this profile requires exactly {START_REVISION!r}{where}")
    pending = list(reversed(lineage[:lineage.index(START_REVISION)]))
    # 2. roles: certified attributes, no cross-membership.
    _check_roles(conn)
    # 3. ownership model, the SoD prerequisite and default privileges.
    owners = _check_ownership_and_defaults(conn)
    owner_owned = {t for t, o in owners.items() if o == OWNER_ROLE}
    if owner_owned - set(CHAIN_ALTERS) != OWNER_OWNED_AT_START:
        _refuse(f"{OWNER_ROLE} owns {sorted(owner_owned)}; expected exactly {sorted(OWNER_OWNED_AT_START)} "
                f"(+ {sorted(CHAIN_ALTERS)} after PREPARE).")
    for table, privileges in RUNTIME_AT_START.items():
        for privilege in privileges:
            if not _has_privilege(conn, APP_ROLE, table, privilege):
                _refuse(f"{APP_ROLE} lacks {privilege} on {table}; the starting grants differ from the recorded model.")
    # 4. schema fingerprint.
    plan = conv.plan(conn)
    missing = sorted(set(plan["tables_the_chain_will_create"]) - CHAIN_CREATES)
    absent = sorted((PRESENT_AT_START | set(CHAIN_ALTERS) | set(CHAIN_REFERENCES)
                     | {TEMPORARY_INSERT_TABLE}) - set(owners))
    if missing or absent:
        _refuse(f"tables missing from the database: {sorted(set(missing) | set(absent))[:8]}")
    present = sorted((CHAIN_CREATES & set(owners))
                     | {v for v in CHAIN_CREATES_VIEWS
                        if conn.execute(text("select to_regclass(:v)"), {"v": f"public.{v}"}).scalar()})
    if present:
        _refuse(f"chain-created object(s) already present before the chain ran: {present}")
    legacy_only = sorted(set(plan["legacy_only_preserved_untouched"]) - PRESENT_AT_START)
    if legacy_only != sorted(conv.MANAGED_LEGACY_ONLY):
        _refuse(f"legacy-only table set differs from the measured baseline: "
                f"{sorted(set(legacy_only) ^ set(conv.MANAGED_LEGACY_ONLY))}")
    for table, columns in PENDING_COLUMNS.items():
        early = sorted(set(columns) & _columns(conn, table))
        if early:
            _refuse(f"column(s) the pending chain adds already exist on {table}: {early}")
    for table, columns in plan["model_only_columns_to_add"].items():
        unexpected = sorted({c for c, _ in columns} - set(PENDING_COLUMNS.get(table, ())))
        if unexpected:
            _refuse(f"unexpected model-only drift on {table}: {unexpected} (no pending revision adds these)")
    # an index that is already invalid would fail the post-chain check only after the chain had committed
    invalid = conn.execute(text("select indexrelid::regclass::text from pg_index where not indisvalid")).scalars().all()
    if invalid:
        _refuse(f"invalid index(es) exist before the chain: {invalid}")
    # 5. what PREPARE must have put in place.
    if after_prepare:
        _check_prepared(conn, owners)
    return {"current": current, "head": heads[0], "pending": pending,
            "to_reown": [t for t in CHAIN_ALTERS if owners[t] != OWNER_ROLE]}


def print_plan(state):
    print("=== MANAGED PLAN, start revision 20260903_delivery_grants (gate PASSED) ===")
    print(f"head                    : {state['head']}")
    print(f"pending revisions ({len(state['pending'])})  : {state['pending']}")
    print(f"[PREPARE] temporary re-own (returned by FINALIZE) : {state['to_reown']}")
    print(f"[PREPARE] REFERENCES -> {OWNER_ROLE} on {list(CHAIN_REFERENCES)}")
    print(f"[PREPARE] temporary INSERT -> {OWNER_ROLE} on {TEMPORARY_INSERT_TABLE}")
    print("No role creation, no destructive DDL; the chain writes alembic_version itself.")


def _grant_held(conn, key):
    kind, name, privilege = _TEMPORARY_GRANTS[key][:3]
    statement = _SCHEMA_GRANT_HELD if kind == "schema" else _TABLE_GRANT_HELD
    return conn.execute(statement, {"o": name, "p": privilege}).scalar()


def prepare(engine, restore_point, become_role=None):
    restore_point = parse_restore_point(restore_point)
    with engine.begin() as conn:
        conv._become(conn, become_role)
        state = gate(conn)
        earlier = read_record(conn)      # a repeat keeps the first restore point and what it added
        added = [key for key in _TEMPORARY_GRANTS if not _grant_held(conn, key)]
        record = {"profile": RECORD_PROFILE,
                  "restore_point": earlier["restore_point"] if earlier else restore_point,
                  "added": sorted(set(added) | set(earlier["added"] if earlier else ()))}
        for key in added:
            conn.execute(_TEMPORARY_GRANTS[key][3])
        for table in CHAIN_ALTERS:
            if table in state["to_reown"]:
                conn.execute(_TO_OWNER[table])
            conn.execute(_APP_DML[table])
        _write_record(conn, record)
        gate(conn, after_prepare=True)      # proven inside the same transaction
        print(f"MANAGED PREPARE applied: temporarily re-owned for the chain={state['to_reown']}; "
              f"added={record['added']}; restore point={record['restore_point']}. No Alembic, no row change.")


def _remove_added(conn):
    """Revoke exactly what PREPARE recorded as added, then clear the record."""
    record = read_record(conn)
    added = record["added"] if record else []
    for key in added:
        conn.execute(_TEMPORARY_GRANTS[key][4])
    _write_record(conn, None)
    return added


def abort_prepare(engine, become_role=None):
    """Undo PREPARE while nothing has been migrated."""
    with engine.begin() as conn:
        conv._become(conn, become_role)
        rows = _versions(conn)
        if rows != [START_REVISION]:
            _refuse(f"ABORT only while the database is still at {START_REVISION}; it is at {rows}.")
        owners = _owners(conn)
        returned = [t for t in CHAIN_ALTERS if owners.get(t) == OWNER_ROLE]
        for table in returned:
            conn.execute(_TO_APP[table])
        removed = _remove_added(conn)
        print(f"ABORT applied: returned to {APP_ROLE}={returned}; revoked={removed}.")


def verify_chain_result(conn):
    """Head reached and the chain itself created everything. Read-only; nothing is repaired here."""
    current = _versions(conn)
    heads = list(_script_directory().get_heads())
    problems = []
    if current != heads:
        problems.append(f"version {current} != single head {heads}")
    expected = {t.name for t in conv._candidate_metadata().sorted_tables} | CHAIN_CREATES
    missing = sorted(expected - conv._existing_tables(conn))
    if missing:
        problems.append(f"tables the chain did not create: {missing}")
    for table, columns in PENDING_COLUMNS.items():
        lost = sorted(set(columns) - _columns(conn, table))
        if lost:
            problems.append(f"columns still missing on {table}: {lost}")
    invalid = conn.execute(text("select indexrelid::regclass::text from pg_index where not indisvalid")).scalars().all()
    if invalid:
        problems.append(f"invalid indexes: {invalid}")
    if problems:
        raise SystemExit("FAILED (post-chain verification): " + "; ".join(problems))


def managed_migrate(sync_url, admin_role, resume_from=None):
    from alembic import command
    from alembic.config import Config
    engine = sa.create_engine(sync_url)
    with engine.begin() as conn:
        state = resume_gate(conn, resume_from) if resume_from else gate(conn, after_prepare=True)
        restore_point = read_record(conn)["restore_point"]
        conv._prove_managed_migration_identity(conn, admin_role)
    os.environ.setdefault("DB_MIGRATION_LOCK_TIMEOUT", DEFAULT_LOCK_TIMEOUT)
    os.environ["DB_MIGRATION_ROLE"] = OWNER_ROLE
    os.environ["DB_APP_ROLE"] = APP_ROLE
    print(f"recorded restore point: {restore_point}")
    print(f"chain: {state['current']} -> {state['head']} ({len(state['pending'])} pending: {state['pending']})")
    print(f"lock_timeout for the chain: {os.environ['DB_MIGRATION_LOCK_TIMEOUT']}")
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", conv._alembic_url(sync_url).replace("%", "%%"))
    with conv._alembic_environment(sync_url):
        command.upgrade(config, "head")
        with engine.connect() as conn:
            verify_chain_result(conn)
        command.upgrade(config, "head")
    with engine.connect() as conn:
        verify_chain_result(conn)
    print(f"second upgrade head: NO-OP (version={state['head']}, heads=1, pending=0)")


def verify_runtime_privileges(conn, removed=()):
    """What the application needs after FINALIZE. Read-only; raises on any difference."""
    owners = _owners(conn)
    problems = []
    owner_owned = {t for t, o in owners.items() if o == OWNER_ROLE}
    expected = (conv.AREA1_OWNER_TABLES & set(owners)) | {"alembic_version", SOD_TABLE}
    if owner_owned != expected:
        problems.append(f"{OWNER_ROLE} ownership differs: {sorted(owner_owned ^ expected)}")
    unreadable = conn.execute(text(
        "select relname from pg_class where relnamespace='public'::regnamespace and relkind in ('r','v') "
        "and not has_table_privilege(:a, oid, 'SELECT') order by 1"), {"a": APP_ROLE}).scalars().all()
    if unreadable:
        problems.append(f"{APP_ROLE} cannot SELECT: {unreadable}")
    for table in sorted(owner_owned):
        if _has_privilege(conn, APP_ROLE, table, "DELETE"):
            problems.append(f"{APP_ROLE} holds DELETE on protected table {table}")
    still = [key for key in removed if _grant_held(conn, key)]
    if still:
        problems.append(f"temporary grant(s) still held by {OWNER_ROLE}: {still}")
    if problems:
        raise SystemExit("REFUSED (post-finalize verification, nothing was changed): " + "; ".join(problems))
    print(f"post-finalize verification: {len(owners)} tables, {APP_ROLE} can read all, no DELETE on "
          f"{len(owner_owned)} protected tables, temporary grants removed={list(removed)}.")


class _SameTransaction:
    """Lets conv.finalize_ownership run inside the caller's transaction instead of committing its own."""

    def __init__(self, conn):
        self._conn = conn

    def begin(self):
        return contextlib.nullcontext(self._conn)


def finalize(engine, become_role=None):
    """One transaction: a failed verification leaves ownership, grants and the record as they were."""
    with engine.begin() as conn:
        conv._become(conn, become_role)
        rows = _versions(conn)
        heads = list(_script_directory().get_heads())
        if rows != heads:
            _refuse(f"FINALIZE requires the database at head {heads}; it is at {rows}. Ownership is left as it is "
                    "(abort at the start revision; otherwise resume or restore).")
        verify_chain_result(conn)       # a run that reached head but failed verification is not finalized
        conv.finalize_ownership(_SameTransaction(conn))
        verify_runtime_privileges(conn, _remove_added(conn))


def main():
    ap = argparse.ArgumentParser(description="Managed migration, start revision 20260903_delivery_grants.")
    ap.add_argument("--database-url", default=os.getenv("DATABASE_URL"))
    step = ap.add_mutually_exclusive_group(required=True)
    step.add_argument("--managed-prepare", action="store_true")
    step.add_argument("--managed-migrate", action="store_true")
    step.add_argument("--managed-resume", action="store_true")
    step.add_argument("--finalize", action="store_true")
    step.add_argument("--abort-prepare", action="store_true")
    ap.add_argument("--i-understand-prepare-writes", action="store_true")
    ap.add_argument("--i-understand-migration-writes", action="store_true")
    ap.add_argument("--i-understand-finalize-writes", action="store_true")
    ap.add_argument("--i-understand-abort-writes", action="store_true")
    ap.add_argument("--restore-point", help="PREPARE: UTC time to restore to, e.g. 2026-01-31T02:00:00Z")
    ap.add_argument("--expected-current", help="RESUME: the revision the database is at now")
    ap.add_argument("--expected-revision", default=START_REVISION,
                    help="must be the start revision of this profile; stated so the caller names it")
    ap.add_argument("--bootstrap-as-role", default=os.getenv("CONV_BOOTSTRAP_ROLE"),
                    help="owner-run steps: session-local SET ROLE (e.g. pgadmin); not a grant")
    ap.add_argument("--admin-role", default=os.getenv("CONV_ADMIN_ROLE", "pgadmin"),
                    help="server-admin role the migration identity must NOT be able to SET ROLE to")
    args = ap.parse_args()
    if args.expected_revision != START_REVISION:
        _refuse(f"this profile only starts at {START_REVISION}, not {args.expected_revision!r}.")
    if not args.database_url:
        raise SystemExit("DATABASE_URL required")
    sync_url = args.database_url.replace("postgresql+asyncpg://", "postgresql://").replace("postgres://", "postgresql://")
    engine = sa.create_engine(sync_url)

    if args.managed_prepare:
        if not args.i_understand_prepare_writes:
            with engine.connect() as conn:
                conv._become(conn, args.bootstrap_as_role)
                print_plan(gate(conn))
            print("\nMANAGED PREPARE DRY-RUN. Add --i-understand-prepare-writes to execute.")
            return
        with step_lock(sync_url):
            prepare(engine, args.restore_point, become_role=args.bootstrap_as_role)
        print("MANAGED PREPARE COMPLETE")
    elif args.managed_migrate:
        if not args.i_understand_migration_writes:
            with engine.connect() as conn:
                print_plan(gate(conn, after_prepare=True))
            print("\nMANAGED MIGRATE DRY-RUN. Add --i-understand-migration-writes to execute.")
            return
        with step_lock(sync_url):
            managed_migrate(sync_url, args.admin_role)
        print("MANAGED MIGRATE COMPLETE")
    elif args.managed_resume:
        if not args.i_understand_migration_writes:
            with engine.connect() as conn:
                print(resume_gate(conn, args.expected_current))
            print("\nMANAGED RESUME DRY-RUN. Add --i-understand-migration-writes to execute.")
            return
        with step_lock(sync_url):
            managed_migrate(sync_url, args.admin_role, resume_from=args.expected_current)
        print("MANAGED RESUME COMPLETE")
    elif args.finalize:
        if not args.i_understand_finalize_writes:
            print("FINALIZE DRY-RUN. Add --i-understand-finalize-writes to execute.")
            return
        with step_lock(sync_url):
            finalize(engine, become_role=args.bootstrap_as_role)
        print("FINALIZE COMPLETE")
    else:
        if not args.i_understand_abort_writes:
            print("ABORT DRY-RUN. Add --i-understand-abort-writes to execute.")
            return
        with step_lock(sync_url):
            abort_prepare(engine, become_role=args.bootstrap_as_role)
        print("ABORT COMPLETE")


if __name__ == "__main__":
    main()

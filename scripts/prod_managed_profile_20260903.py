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
     privileges and one temporary INSERT used by the provenance backfill.
  2. --managed-migrate   (migration identity)  Gate, identity proof, chain to
     head, post-chain verification, second upgrade no-op.
     --managed-resume    (migration identity)  Only from the two revisions where
     the chain commits before a concurrent index build; --expected-current must
     name the one the database is at.
  3. --finalize          (owner-run)  Head only. In one transaction: verifies the
     chain result, returns ownership, removes exactly what step 1 added and
     verifies the application's effective privileges. Safe to run again.
     --abort-prepare     (owner-run)  Only while the database is still at the
     start revision: undoes exactly what step 1 recorded.

The ledger is a JSON comment on alembic_version: operation id, restore point,
every ownership change, the grants added, and the state:

  (none) -> PREPARED -> MIGRATING -> MIGRATED -> FINALIZED
                |            |-> STOPPED (resume, or abort at the start revision)
                |            '-> VERIFICATION_FAILED (repair, then finalize)
                '-> ABORTED (a later PREPARE starts a new operation)

A missing, partial, foreign or edited ledger is never rebuilt: the step is
refused and the comment is left as evidence. The restore point is a time the
operator states; this script cannot prove that a backup covers it.

Every step except ABORT names where it is going with --target-revision. There
are two choices, there is no default, and the one stated must be the single head
of the checked-out repository:
  20261205_usps_call_quota          31 revisions
  20261207_intake_snapshot_writer   32 revisions (a release that contains it)
PREPARE records the choice; MIGRATE, RESUME and FINALIZE refuse another one.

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
import hashlib
import json
import os
import re
import sys
import uuid

import sqlalchemy as sa
from sqlalchemy import text

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prod_legacy_convergence as conv  # noqa: E402

OWNER_ROLE = conv.OWNER_ROLE
APP_ROLE = conv.APP_ROLE
START_REVISION = "20260903_delivery_grants"
BASE_TARGET = "20261205_usps_call_quota"
SNAPSHOT_WRITER_TARGET = "20261207_intake_snapshot_writer"
#: The revisions this profile can run to. Never inferred: see _pinned_target and --target-revision.
TARGETS = (BASE_TARGET, SNAPSHOT_WRITER_TARGET)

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
START_COLUMN_UPDATES = {
    "rce_ingestion_runs": frozenset({"completed_at", "issues_generated", "records_evaluated", "run_status"}),
    "rce_source_records": frozenset({"canonical_entity_id", "promotion_status"}),
}
SOD_TABLE = "review_decision_events"
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
#: The application's exact rights after FINALIZE on the tables docuaction_owner keeps: append-only unless named.
PROTECTED_TABLES = conv.AREA1_OWNER_TABLES | {SOD_TABLE, "alembic_version"}
PROTECTED_READ_ONLY = frozenset({"alembic_version", "rce_source_policies"})
PROTECTED_UPDATABLE = frozenset({"rce_delivery_stage_events", "rce_delivery_jobs", "rce_disposition_followups",
                                 "iqvia_snapshot_reconciliation", "usps_call_quota"})
HEAD_COLUMN_UPDATES = {
    "rce_ingestion_runs": START_COLUMN_UPDATES["rce_ingestion_runs"] | {"assessment_metadata"},
    "rce_source_records": START_COLUMN_UPDATES["rce_source_records"],
    "rce_preflight_run": frozenset({"classification_gate", "completed_at", "error", "findings_count",
                                    "normalizations_count", "records_evaluated", "status", "summary"}),
    "source_snapshot": frozenset({"metadata", "record_count"}),
}
REQUIRED_INDEXES = ("ix_iqvia_affil_snapshot_org_npi", "ix_iqvia_affil_snapshot_org_ccn", "ix_iqvia_hcp_snapshot_npi")
#: What a target adds to the lists above and below.
TARGET_COLUMN_UPDATES = {SNAPSHOT_WRITER_TARGET: {"rce_source_intakes": frozenset({"source_metadata"})}}
#: trigger -> (table, function, tgtype, the column of its UPDATE OF list)
TARGET_TRIGGERS = {SNAPSHOT_WRITER_TARGET: {
    "trg_rce_source_intakes_runtime_metadata_guard": (
        "rce_source_intakes", "rce_source_intakes_runtime_metadata_guard", 19, "source_metadata")}}
#: pg_trigger.tgtype: row=1, before=2, insert=4, delete=8, update=16, truncate=32.
_ROW_INSERT, _ROW_DELETE, _ROW_UPDATE, _ROW_UPDATE_DELETE, _TRUNCATE = 7, 11, 19, 27, 34
#: trigger -> (its table, the function it runs, when it fires). A name alone, or on another table, does not count.
REQUIRED_TRIGGERS = {
    "trg_area1_intake_mutation": (
        "rce_source_intakes", "area1_log_mutation", _ROW_UPDATE_DELETE),
    "trg_area1_record_delete": (
        "rce_source_records", "area1_log_mutation", _ROW_DELETE),
    "trg_area1_record_mutation": (
        "rce_source_records", "area1_log_mutation", _ROW_UPDATE),
    "trg_review_event_sod": (
        "review_decision_events", "review_event_enforce_sod", _ROW_INSERT),
    "trg_review_event_append_only_rows": (
        "review_decision_events", "review_event_append_only_guard", _ROW_UPDATE_DELETE),
    "trg_review_event_append_only_trunc": (
        "review_decision_events", "review_event_append_only_guard", _TRUNCATE),
    "trg_iqvia_assess_append_only": (
        "iqvia_advisory_assessment", "iqvia_advisory_assessment_append_only", _ROW_UPDATE_DELETE),
    "trg_iqvia_adv_outcome_append_only": (
        "iqvia_advisory_comparison_outcome", "iqvia_advisory_comparison_outcome_append_only", _ROW_UPDATE_DELETE),
    "trg_iqvia_flg07_append_only": (
        "iqvia_flg07_record_outcome", "iqvia_flg07_record_outcome_append_only", _ROW_UPDATE_DELETE),
    "trg_rce_preflight_run_guard": (
        "rce_preflight_run", "rce_preflight_run_guard", _ROW_UPDATE_DELETE),
    "trg_rce_record_comments_append_only": (
        "rce_record_comments", "rce_record_comments_append_only", _ROW_UPDATE_DELETE),
    "trg_rce_record_comments_guard": (
        "rce_record_comments", "rce_record_comments_guard", _ROW_INSERT),
    "trg_rce_record_sam_screening_append_only": (
        "rce_record_sam_screenings", "rce_record_sam_screening_append_only", _ROW_UPDATE_DELETE),
    "trg_rce_record_sam_screening_guard": (
        "rce_record_sam_screenings", "rce_record_sam_screening_guard", _ROW_INSERT),
    "trg_rce_npi_research_append_only": (
        "rce_supplemental_npi_research", "rce_npi_research_append_only", _ROW_UPDATE_DELETE),
    "trg_rce_npi_research_guard": (
        "rce_supplemental_npi_research", "rce_npi_research_guard", _ROW_INSERT),
    "trg_source_snapshot_guard": (
        "source_snapshot", "source_snapshot_guard", _ROW_UPDATE_DELETE),
}
#: The only required trigger with a WHEN condition. None of those above names UPDATE OF columns.
CONDITIONAL_TRIGGERS = frozenset({"trg_area1_record_mutation"})
#: Its condition: any evidence column changed. Compared without spacing, brackets and ::text casts.
_EVIDENCE_COLUMNS = ("raw_line", "parsed", "record_sha256", "line_number", "field_count", "parse_status",
                     "source_rce_id")
AREA1_CONDITION = "or".join(f"old.{c}isdistinctfromnew.{c}" for c in _EVIDENCE_COLUMNS)
SOD_FUNCTION = "review_event_enforce_sod"
GUARD_FUNCTION = "review_event_append_only_guard"
SOD_REVISION = "20261012_sod_db_enforcement"
#: Bounds every lock wait of the chain, so it fails instead of queueing behind the application. This also
#: bounds the waits of a concurrent index build for older transactions; such a failure is resumable.
DEFAULT_LOCK_TIMEOUT = "60s"
#: The revisions the chain can be left at after committing: the ones before each concurrent index build.
RESUME_REVISIONS = ("20261008_record_check_results", "20261030_default_routing_prov")
RECORD_PROFILE = "managed-20260903"
RECORD_VERSION = 3
STATES = ("PREPARED", "MIGRATING", "STOPPED", "VERIFICATION_FAILED", "MIGRATED", "FINALIZED", "ABORTED")
#: Held by every writing step. Without it an ABORT started while the first chain segment is still uncommitted
#: would still read the start revision and take ownership back underneath the migration.
LOCK_KEY = "docuaction.managed_migration"
_TRY_LOCK = text("select pg_try_advisory_lock(hashtext(:key))")
#: Held on the session that writes, so it cannot be lost while the write goes on: by alembic/env.py on the
#: connection that runs the chain, and for one transaction by every other step that writes.
CHAIN_KEY = "docuaction.managed_chain"
_TRY_CHAIN_XACT = text("select pg_try_advisory_xact_lock(hashtext(:key))")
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
#: The recorded model never gives the owner role these outside the migration window.
NEVER_BEFORE_PREPARE = ("references:tefca_entity_versions", "references:tefca_entity_relationships",
                        "insert:tefca_reg_audit_log")
_SCHEMA_GRANT_HELD = text(
    "select exists(select 1 from pg_namespace n cross join lateral aclexplode(n.nspacl) a "
    "where n.nspname = :o and a.grantee = to_regrole('docuaction_owner') and a.privilege_type = :p)")
_TABLE_GRANT_HELD = text(
    "select exists(select 1 from pg_class c cross join lateral aclexplode(c.relacl) a "
    "where c.oid = to_regclass('public.' || :o) and a.grantee = to_regrole('docuaction_owner') "
    "and a.privilege_type = :p)")
_OWNER_LOCK_TIMEOUT = text("set local lock_timeout = '60s'")
_AS_OWNER_ROLE = text("set local role docuaction_owner")
_SERVER_NOW = text("select now()")
_DATABASE_NAME = text("select current_database()")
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


def _hold_for_write(conn):
    if not conn.execute(_TRY_CHAIN_XACT, {"key": CHAIN_KEY}).scalar():
        _refuse("the chain or another step is still writing to this database; nothing was done.")


def _pinned_target(script=None):
    """The repository's single head, which must be one of the rehearsed targets, so a later revision cannot ride
    along on a run that never rehearsed it."""
    heads = list((script or _script_directory()).get_heads())
    if len(heads) != 1 or heads[0] not in TARGETS:
        _refuse(f"repository heads are {heads}; this profile runs only to {' or '.join(TARGETS)}. Use the rehearsed "
                "release, or review and rehearse the newer revision first.")
    return heads[0]


def _require_stated_target(stated):
    if stated not in TARGETS:
        _refuse(f"state --target-revision, one of {list(TARGETS)}; got {stated!r}. It is never inferred.")
    head = _pinned_target()
    if stated != head:
        _refuse(f"--target-revision {stated} is not the head of this checkout ({head}).")


def _require_recorded_target(record):
    head = _pinned_target()
    if record["target"] != head:
        _refuse(f"this run was prepared for target {record['target']}; this checkout's head is {head}. Use the "
                "release the run was prepared with.")


def _script_directory():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    return ScriptDirectory.from_config(Config("alembic.ini"))


def _versions(conn):
    if "alembic_version" not in conv._existing_tables(conn):
        _refuse("alembic_version is ABSENT - this is not the already-managed database.")
    return conn.execute(text("select version_num from public.alembic_version")).scalars().all()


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


def _app_table_privileges(conn, table):
    return {p for p in TABLE_PRIVILEGES if _has_privilege(conn, APP_ROLE, table, p)}


def _app_column_updates(conn, table):
    """Columns updatable only through column grants."""
    return set(conn.execute(text(
        "select attname from pg_attribute where attrelid = to_regclass(:t) and attnum > 0 and not attisdropped "
        "and has_column_privilege(:r, attrelid, attnum, 'UPDATE') and not has_table_privilege(:r, attrelid, 'UPDATE')"),
        {"r": APP_ROLE, "t": f"public.{table}"}).scalars())


def _stray_column_grants(conn):
    """Column-level INSERT or REFERENCES the application can effectively use on protected tables, however it was
    granted (itself, PUBLIC, another role). A table-level check does not report these, and no step creates one."""
    return [f"{t}.{c} {p}" for t, c, p in conn.execute(text(
        "select c.relname, a.attname, p.name from pg_class c "
        "join pg_attribute a on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped "
        "cross join (values ('INSERT'), ('REFERENCES')) as p(name) "
        "where c.relnamespace='public'::regnamespace and c.relkind = 'r' and c.relname = any(:t) "
        "and has_column_privilege(:r, c.oid, a.attnum, p.name) and not has_table_privilege(:r, c.oid, p.name) "
        "order by 1, 2, 3"),
        {"r": APP_ROLE, "t": sorted(PROTECTED_TABLES)}).all()]


def _foreign_writers(conn):
    """Direct grants of anything but SELECT on a protected table, or one of its columns, to a login other than the
    two roles of the model (PUBLIC included). Rights reached through membership of a role are not listed here."""
    return [f"{who}: {privilege} on {name}" for name, who, privilege in conn.execute(text(
        "select g.name, case when g.grantee = 0 then 'PUBLIC' else g.grantee::regrole::text end, g.privilege_type "
        "from (select c.relname::text as name, a.grantee, a.privilege_type from pg_class c "
        "      cross join lateral aclexplode(c.relacl) a "
        "      where c.relnamespace='public'::regnamespace and c.relname = any(:t) "
        "      union select c.relname || '.' || t.attname, a.grantee, a.privilege_type from pg_class c "
        "      join pg_attribute t on t.attrelid = c.oid and not t.attisdropped "
        "      cross join lateral aclexplode(t.attacl) a "
        "      where c.relnamespace='public'::regnamespace and c.relname = any(:t)) g "
        "where g.privilege_type <> 'SELECT' and g.grantee <> all (array[to_regrole('docuaction_app')::oid, "
        "to_regrole('docuaction_owner')::oid]) order by 1, 2, 3"), {"t": sorted(PROTECTED_TABLES)}).all()]


def _row_security(conn):
    """Tables with row-level security. The ownership moves would change who is exempt from their policies."""
    return conn.execute(text(
        "select relname from pg_class where relnamespace='public'::regnamespace and relkind in ('r', 'p') "
        "and (relrowsecurity or relforcerowsecurity) order by 1")).scalars().all()


def _check_ownership_round_trip(conn, tables):
    """ALTER ... OWNER merges the new owner's own grants into the owner entry, so giving the table back would
    silently drop a grant docuaction_owner already holds on it. Refuse before anything moves."""
    held = conn.execute(text(
        "with moving as (select c.oid from pg_class c where c.relnamespace='public'::regnamespace "
        "                and c.relname = any(:t)), "
        "rel as (select oid from moving union select d.objid from pg_depend d join moving m on m.oid = d.refobjid "
        "        join pg_class s on s.oid = d.objid and s.relkind = 'S' "
        "        where d.classid = 'pg_class'::regclass and d.refclassid = 'pg_class'::regclass) "
        "select g.name, g.privilege_type from ("
        "  select c.relname::text as name, a.grantee, a.privilege_type from rel join pg_class c on c.oid = rel.oid "
        "  cross join lateral aclexplode(c.relacl) a "
        "  union select c.relname || '.' || t.attname, a.grantee, a.privilege_type from rel "
        "  join pg_class c on c.oid = rel.oid join pg_attribute t on t.attrelid = c.oid and not t.attisdropped "
        "  cross join lateral aclexplode(t.attacl) a) g "
        "where g.grantee = to_regrole('docuaction_owner') order by 1, 2"), {"t": list(tables)}).all()
    if held:
        _refuse(f"{OWNER_ROLE} already holds {[f'{p} on {n}' for n, p in held]} on object(s) PREPARE would move; "
                "returning ownership would erase it. A DBA must record it, REVOKE it, and GRANT it again after "
                "FINALIZE if still wanted.")
    for table in tables:
        lacking = sorted(set(TABLE_PRIVILEGES) - _app_table_privileges(conn, table))
        if lacking:
            _refuse(f"{APP_ROLE} has revoked {lacking} from itself on {table}; the ownership round trip would give "
                    "it back. This case needs a reviewed change.")


def _function_owners(conn, name):
    return conn.execute(text(
        "select proowner::regrole::text from pg_proc where pronamespace='public'::regnamespace "
        "and proname = :n"), {"n": name}).scalars().all()


def _pending_from_current(conn):
    """Revisions between the database's current revision and the pinned target, by the checkout's own history."""
    script = _script_directory()
    current = _versions(conn)
    lineage = [r.revision for r in script.iterate_revisions(_pinned_target(script), None)]
    return lineage[:lineage.index(current[0])] if len(current) == 1 and current[0] in lineage else lineage


def _check_sod_prerequisite(conn, owners):
    runbook = "apply docs/SOD_DB_OWNERSHIP_PREREQUISITE.sql (DBA step) first"
    if owners.get(SOD_TABLE) != OWNER_ROLE:
        _refuse(f"{SOD_TABLE} is owned by {owners.get(SOD_TABLE)}, not {OWNER_ROLE} - {runbook}.")
    function_owners = _function_owners(conn, SOD_FUNCTION)
    # Before 20261012_sod_db_enforcement an absent function is not a refusal: the runbook moves the function only
    # when it exists, and that revision creates it (CREATE OR REPLACE) while running as the owner role, so it is
    # then owner-owned. Once that revision is applied (a resume) the function must exist. Any other owner, or
    # more than one function of that name, is always refused.
    sod_revision_applied = SOD_REVISION not in _pending_from_current(conn)
    if not function_owners and not sod_revision_applied:
        print(f"NOTE: function {SOD_FUNCTION} does not exist; revision 20261012_sod_db_enforcement creates it "
              f"as {OWNER_ROLE}. A database built by the chain has it since 20260825_qa_events - confirm why "
              f"this one does not before continuing.")
    elif function_owners != [OWNER_ROLE]:
        _refuse(f"function {SOD_FUNCTION} owner(s) {function_owners}, expected [{OWNER_ROLE}] - {runbook}.")
    # the append-only guard is created by the same revision; one left behind under another owner would stop the
    # chain part-way (CREATE OR REPLACE needs ownership), so it is refused here instead
    guard_owners = _function_owners(conn, GUARD_FUNCTION)
    if guard_owners not in ([], [OWNER_ROLE]):
        _refuse(f"function {GUARD_FUNCTION} owner(s) {guard_owners}, expected [{OWNER_ROLE}] or absent - {runbook}.")
    held = [p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
            if _has_privilege(conn, APP_ROLE, SOD_TABLE, p)]
    if held != ["SELECT", "INSERT"]:
        _refuse(f"{APP_ROLE} holds {held} on {SOD_TABLE}, expected exactly SELECT and INSERT - {runbook}.")


def _digest(record):
    body = {k: v for k, v in record.items() if k != "digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _intact(record, database):
    ownership = record["ownership"]
    return (record["profile"] == RECORD_PROFILE and record["version"] == RECORD_VERSION
            and record["digest"] == _digest(record) and record["database"] == database
            and record["state"] in STATES and bool(record["operation_id"]) and bool(record["restore_point"])
            and record["target"] in TARGETS
            and set(record["added"]) <= set(_TEMPORARY_GRANTS)
            and sorted(e["object"] for e in ownership) == sorted(CHAIN_ALTERS)
            and all(e["type"] == "table" and e["original_owner"] == APP_ROLE
                    and e["temporary_owner"] == OWNER_ROLE and e["changed"] is True for e in ownership))


def read_record(conn):
    """The ledger, or None when there is no comment. Anything that is not an intact ledger is refused."""
    raw = conn.execute(_READ_RECORD).scalar()
    if not raw:
        return None
    try:
        record = json.loads(raw)
        valid = _intact(record, conn.execute(_DATABASE_NAME).scalar())
    except (ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        _refuse("alembic_version carries a comment that is not an intact PREPARE record of this profile for this "
                "database (foreign, partial or edited). Nothing was changed and the comment is left as evidence: "
                "recover the original record, or restore to the recorded restore point.")
    return record


def _write_record(conn, record):
    record["digest"] = _digest(record)
    conn.execute(_STAGE_RECORD, {"record": json.dumps(record, sort_keys=True)})
    conn.execute(_STORE_RECORD)


def _set_state(engine, state, operation_id, after, become_role=None, required=False, **extra):
    """Record a state in its own transaction. Recording an outcome never hides the original error; a state that
    recovery depends on (required) must be written or the step stops."""
    try:
        with engine.begin() as conn:
            if become_role:
                conv._become(conn, become_role)
            else:
                conn.execute(_AS_OWNER_ROLE)
            _hold_for_write(conn)
            record = read_record(conn)
            if record is None or record["operation_id"] != operation_id or record["state"] not in after:
                found = (record["operation_id"], record["state"]) if record else None
                _refuse(f"{state} is only written over {list(after)} of operation {operation_id}; found {found}.")
            record.update(state=state, **extra)
            _write_record(conn, record)
    except (sa.exc.SQLAlchemyError, SystemExit) as error:
        if required:
            _refuse(f"could not record state {state} ({type(error).__name__}); the chain was not started and no "
                    "revision was applied.")
        print(f"WARNING: could not record state {state}: {type(error).__name__}")


def parse_restore_point(value):
    """A past UTC time within the last 24 hours, e.g. 2026-01-31T02:00:00Z."""
    try:
        moment = datetime.datetime.fromisoformat((value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        moment = None
    if moment is None or moment.utcoffset() != datetime.timedelta(0):
        _refuse("--restore-point must be an ISO 8601 UTC time such as 2026-01-31T02:00:00Z.")
    age = datetime.datetime.now(datetime.timezone.utc) - moment
    if not datetime.timedelta(0) <= age <= datetime.timedelta(hours=24):
        _refuse(f"--restore-point (given or recorded) {value} is in the future or older than 24 hours.")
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
    member_of = conn.execute(text("select roleid::regrole::text from pg_auth_members "
                                  "where member = to_regrole(:a) order by 1"), {"a": APP_ROLE}).scalars().all()
    if member_of:      # rights reached through another role are outside every check below
        _refuse(f"{APP_ROLE} is a member of {member_of}; the recorded model gives it no role.")


def _check_ownership_and_defaults(conn):
    # handing a table back needs the receiving role to hold CREATE on the schema, or ABORT and FINALIZE cannot
    if not conn.execute(text("select has_schema_privilege(:a, 'public', 'CREATE')"), {"a": APP_ROLE}).scalar():
        _refuse(f"{APP_ROLE} lacks CREATE on schema public, so ownership could not be returned to it. Nothing was "
                "done; a DBA must restore that privilege first.")
    owners = _owners(conn)
    foreign = sorted(t for t, o in owners.items() if o not in (APP_ROLE, OWNER_ROLE))
    if foreign:
        _refuse(f"{len(foreign)} table(s) owned by neither {APP_ROLE} nor {OWNER_ROLE}: {foreign[:8]}")
    _check_sod_prerequisite(conn, owners)
    secured = _row_security(conn)
    if secured:
        _refuse(f"row-level security is enabled on {secured}; the ownership moves would change which rows the "
                "application sees. A DBA must review it first.")
    writers = _foreign_writers(conn)
    if writers:
        _refuse(f"other login(s) hold write rights on protected tables: {writers}. A DBA must revoke them first.")
    if conn.execute(text(
            "select count(*) from pg_default_acl where defaclobjtype = 'r' "
            "and defaclrole = to_regrole(:o)"), {"o": OWNER_ROLE}).scalar():
        _refuse(f"default table privileges exist for objects created by {OWNER_ROLE}; they would widen the "
                "grants of the tables the chain creates.")
    return owners


def _check_prepared(conn, owners, states=("PREPARED", "MIGRATING", "STOPPED")):
    """What PREPARE must have put in place, including its record. Returns the record."""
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
    # a sequence owned by a column moves with its table; the application must still be able to use it
    unusable = conn.execute(text(
        "select s.relname from pg_depend d join pg_class s on s.oid = d.objid join pg_class t on t.oid = d.refobjid "
        "where d.classid = 'pg_class'::regclass and d.refclassid = 'pg_class'::regclass and d.deptype = 'a' "
        "and t.relnamespace = 'public'::regnamespace and t.relname = any(:t) "
        "and case when s.relkind = 'S' then not has_sequence_privilege(:a, s.oid, 'USAGE') end order by 1"),
        {"a": APP_ROLE, "t": list(CHAIN_ALTERS)}).scalars().all()
    if unusable:
        _refuse(f"{APP_ROLE} could not use sequence(s) {unusable} after the ownership move; its inserts would fail "
                "during the window. This case needs a reviewed change.")
    record = read_record(conn)
    if record is None or record["state"] not in states:
        found = record["state"] if record else "none"
        _refuse(f"no PREPARE record with a restore point in a state that allows this step (found: {found}).")
    _require_recorded_target(record)
    return record


def resume_gate(conn, expected_current):
    """Fail-closed gate for continuing a chain that stopped after committing. Read-only."""
    if expected_current not in RESUME_REVISIONS:
        _refuse(f"resume needs --expected-current, one of {list(RESUME_REVISIONS)}; got {expected_current!r}.")
    rows = _versions(conn)
    if rows != [expected_current]:
        _refuse(f"alembic_version={rows} but --expected-current is {expected_current!r}.")
    script = _script_directory()
    heads = [_pinned_target(script)]
    lineage = [r.revision for r in script.iterate_revisions(heads[0], None)]
    pending = list(reversed(lineage[:lineage.index(expected_current)]))
    _check_roles(conn)
    owners = _check_ownership_and_defaults(conn)
    owner_owned = {t for t, o in owners.items() if o == OWNER_ROLE}
    unexpected = sorted(owner_owned - OWNER_OWNED_AT_START - set(CHAIN_ALTERS) - CHAIN_CREATES)
    if unexpected or not OWNER_OWNED_AT_START <= owner_owned:
        _refuse(f"{OWNER_ROLE} ownership differs from a stopped run: unexpected={unexpected}, "
                f"missing={sorted(OWNER_OWNED_AT_START - owner_owned)}")
    record = _check_prepared(conn, owners, states=("MIGRATING", "STOPPED"))
    if record.get("stopped_at") not in (None, expected_current):
        _refuse(f"the record says the chain stopped at {record['stopped_at']!r}, not {expected_current!r}.")
    return {"current": expected_current, "head": heads[0], "pending": pending}


def gate(conn, after_prepare=False):
    """Fail-closed precondition gate. Read-only."""
    # 1. lineage: exactly one row, exactly the start revision, strictly behind one head.
    rows = _versions(conn)
    if len(rows) != 1:
        _refuse(f"alembic_version holds {len(rows)} rows; expected exactly one.")
    script = _script_directory()
    heads = [_pinned_target(script)]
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
        held = _app_table_privileges(conn, table)
        for privilege in privileges:
            if privilege not in held:
                _refuse(f"{APP_ROLE} lacks {privilege} on {table}; the starting grants differ from the recorded model.")
        # found now rather than by FINALIZE, after the chain has committed
        excess = sorted(held - set(privileges))
        columns = _app_column_updates(conn, table)
        if excess or columns != set(START_COLUMN_UPDATES.get(table, ())):
            _refuse(f"{APP_ROLE} rights on {table} differ from the recorded model: extra={excess}, "
                    f"column updates={sorted(columns)}.")
    stray = _stray_column_grants(conn)
    if stray:
        _refuse(f"{APP_ROLE} holds column grant(s) beyond the recorded model: {stray}. Revoke them (DBA) first.")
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
    # an ownership round trip must be able to leave the grants of the tables still to move exactly as they are
    _check_ownership_round_trip(conn, [t for t in CHAIN_ALTERS if owners[t] != OWNER_ROLE])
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


def _never_effective(conn):
    """Which of the never-outside-the-window rights the owner role can use, however they reach it."""
    return [k for k in NEVER_BEFORE_PREPARE if _has_privilege(
        conn, OWNER_ROLE, _TEMPORARY_GRANTS[k][1], _TEMPORARY_GRANTS[k][2])]


def _grants_to_remove(conn, recorded):
    """What the record says PREPARE added, plus every grant the model never has outside the window that is
    actually held, whatever the record says."""
    return sorted(set(recorded) | {k for k in NEVER_BEFORE_PREPARE if _grant_held(conn, k)})


def prepare(engine, restore_point, become_role=None):
    restore_point = parse_restore_point(restore_point)
    with engine.begin() as conn:
        conv._become(conn, become_role)
        conn.execute(_OWNER_LOCK_TIMEOUT)
        _hold_for_write(conn)
        state = gate(conn)
        earlier = read_record(conn)
        active = earlier if earlier and earlier["state"] != "ABORTED" else None
        if active is not None:
            parse_restore_point(active["restore_point"])    # the recorded one is kept, so it must still be usable
            _require_recorded_target(active)
        if active is None:
            moved = sorted(set(CHAIN_ALTERS) - set(state["to_reown"]))
            if moved:
                _refuse(f"{moved} already owned by {OWNER_ROLE} but there is no active PREPARE record. The record "
                        "is not recreated: recover it, return ownership by hand, or restore.")
            standing = _never_effective(conn)
            if standing:
                _refuse(f"{OWNER_ROLE} already holds {standing}, which PREPARE adds and FINALIZE or ABORT remove. "
                        "A DBA must account for it and revoke it first.")
            asked = datetime.datetime.fromisoformat(restore_point.replace("Z", "+00:00"))
            if asked > conn.execute(_SERVER_NOW).scalar():
                _refuse(f"restore point {restore_point} is later than the database's own clock.")
        elif state["to_reown"]:
            _refuse(f"{state['to_reown']} no longer owned by {OWNER_ROLE} although a PREPARE record exists.")
        added = [key for key in _TEMPORARY_GRANTS if not _grant_held(conn, key)]
        record = dict(active) if active else {
            "profile": RECORD_PROFILE, "version": RECORD_VERSION, "operation_id": uuid.uuid4().hex,
            "database": conn.execute(_DATABASE_NAME).scalar(), "restore_point": restore_point, "added": [],
            "target": state["head"],
            "ownership": [{"object": t, "type": "table", "original_owner": APP_ROLE, "temporary_owner": OWNER_ROLE,
                           "changed": t in state["to_reown"]} for t in CHAIN_ALTERS]}
        record.update(state="PREPARED", added=sorted(set(added) | set(record["added"])), stopped_at=None, failure=[])
        for key in added:
            conn.execute(_TEMPORARY_GRANTS[key][3])
        for table in CHAIN_ALTERS:
            if table in state["to_reown"]:
                conn.execute(_TO_OWNER[table])
            conn.execute(_APP_DML[table])
        _write_record(conn, record)
        gate(conn, after_prepare=True)      # proven inside the same transaction
        print(f"MANAGED PREPARE applied: temporarily re-owned for the chain={state['to_reown']}; "
              f"added={record['added']}; restore point={record['restore_point']}; operation={record['operation_id']}; "
              f"target={record['target']}. "
              "No Alembic, no row change.")


def abort_prepare(engine, become_role=None):
    """Undo exactly what PREPARE recorded, only while nothing has been migrated."""
    with engine.begin() as conn:
        conv._become(conn, become_role)
        conn.execute(_OWNER_LOCK_TIMEOUT)
        _hold_for_write(conn)
        rows = _versions(conn)
        if rows != [START_REVISION]:
            _refuse(f"ABORT only while the database is still at {START_REVISION}; it is at {rows}. A revision has "
                    "been committed: resume, or restore to the recorded restore point.")
        record = read_record(conn)
        owners = _owners(conn)
        if record is None or record["state"] == "ABORTED":
            moved = sorted(t for t in CHAIN_ALTERS if owners.get(t) == OWNER_ROLE)
            if moved:
                _refuse(f"{moved} owned by {OWNER_ROLE} but there is no active PREPARE record; ownership is not "
                        "guessed. Recover the record, or return ownership by hand.")
            standing = _never_effective(conn)
            if standing:
                _refuse(f"{OWNER_ROLE} holds {standing} but there is no active PREPARE record.")
            print("ABORT: nothing is prepared; nothing changed.")
            return
        # decided from the database as it is now; the record only adds to what is removed
        drift = sorted(t for t in CHAIN_ALTERS if owners.get(t) != OWNER_ROLE)
        if drift:
            _refuse(f"owner of {drift} is not what PREPARE left; nothing was changed.")
        for table in CHAIN_ALTERS:
            conn.execute(_TO_APP[table])
        revoked = _grants_to_remove(conn, record["added"])
        for key in revoked:
            conn.execute(_TEMPORARY_GRANTS[key][4])
        owners = _owners(conn)
        left = ([t for t in CHAIN_ALTERS if owners.get(t) != APP_ROLE]
                + sorted({k for k in revoked if _grant_held(conn, k)} | set(_never_effective(conn))))
        if left:
            _refuse(f"ABORT could not restore {left}; nothing was changed.")
        if _versions(conn) != [START_REVISION]:
            _refuse("a revision was committed while ABORT was running; nothing was changed.")
        record.update(state="ABORTED")
        _write_record(conn, record)
        kept = [k for k in _TEMPORARY_GRANTS if _grant_held(conn, k)]
        print(f"ABORT applied: returned to {APP_ROLE}={list(CHAIN_ALTERS)}; revoked={revoked}.")
        print(f"Still held by {OWNER_ROLE} and not recorded as added by PREPARE (confirm they existed before): {kept}")


def _condition_of(definition):
    """The WHEN condition inside a pg_get_triggerdef() text, normalised; empty when there is none."""
    found = re.search(r"\sWHEN\s(.*)\sEXECUTE\s", definition or "", re.S)
    return re.sub(r"::text|[\s()]", "", found.group(1)).lower() if found else ""


def verify_chain_result(conn):
    """Head reached and the chain itself created everything. Read-only; nothing is repaired here."""
    current = _versions(conn)
    heads = [_pinned_target()]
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
    for kind, wanted, statement in (
            ("views", CHAIN_CREATES_VIEWS, text("select relname from pg_class where relkind='v' "
                                                 "and relnamespace='public'::regnamespace")),
            ("indexes", REQUIRED_INDEXES, text("select relname from pg_class where relkind='i' "
                                               "and relnamespace='public'::regnamespace")),
            ("enabled triggers",
             [f"{n} on {t} runs {f} type {e} when={n in CONDITIONAL_TRIGGERS} cols="
              for n, (t, f, e) in REQUIRED_TRIGGERS.items()]
             + [f"{n} on {t} runs {f} type {e} when=False cols={column}"
                for n, (t, f, e, column) in TARGET_TRIGGERS.get(heads[0], {}).items()], text(
                 "select g.tgname || ' on ' || c.relname || ' runs ' || p.proname || ' type ' || g.tgtype "
                 "|| ' when=' || case when g.tgqual is null then 'False' else 'True' end "
                 "|| ' cols=' || coalesce((select string_agg(a.attname, ',' order by a.attname) from pg_attribute a "
                 "where a.attrelid = g.tgrelid and a.attnum = any(g.tgattr::int2[])), '') "
                 "from pg_trigger g join pg_class c on c.oid = g.tgrelid join pg_proc p on p.oid = g.tgfoid "
                 "where c.relnamespace='public'::regnamespace and p.pronamespace='public'::regnamespace "
                 "and not g.tgisinternal and g.tgenabled in ('O','A')"))):   # fires for normal sessions
        absent = sorted(set(wanted) - set(conn.execute(statement).scalars()))
        if absent:
            problems.append(f"{kind} missing: {absent}")
    definition = conn.execute(text(
        "select pg_get_triggerdef(oid) from pg_trigger where tgname = 'trg_area1_record_mutation' "
        "and tgrelid = to_regclass('public.rce_source_records')")).scalar()
    if _condition_of(definition) != AREA1_CONDITION:
        problems.append("trg_area1_record_mutation does not have its expected WHEN condition")
    for function in (SOD_FUNCTION, GUARD_FUNCTION):     # one function each, owned by the owner role
        found = _function_owners(conn, function)
        if found != [OWNER_ROLE]:
            problems.append(f"function {function} owner(s) {found}, expected [{OWNER_ROLE}]")
    if problems:
        raise SystemExit("FAILED (post-chain verification): " + "; ".join(problems))


def _require_inherited_owner_membership(conn):
    """The gate reads owner-owned tables as the login itself, before any SET ROLE. A membership granted WITH
    INHERIT FALSE (or to a NOINHERIT login) would end in `permission denied for table alembic_version`; say so."""
    row = conn.execute(text(
        "select session_user, pg_has_role(session_user, :o, 'MEMBER'), pg_has_role(session_user, :o, 'USAGE')"),
        {"o": OWNER_ROLE}).one()
    if not row[1]:
        _refuse(f"{row[0]} is not a member of {OWNER_ROLE}; the mapping step (GRANT {OWNER_ROLE} TO the migration "
                f"identity) has not been done for this login. Nothing was changed.")
    if not row[2]:
        _refuse(f"{row[0]} is a member of {OWNER_ROLE} but the membership does not inherit, so the checks cannot "
                f"read the owner's tables. An administrator re-grants it: GRANT {OWNER_ROLE} TO \"{row[0]}\" "
                f"WITH INHERIT TRUE. Nothing was changed.")


def managed_migrate(sync_url, admin_role, resume_from=None, new_restore_point=None):
    from alembic import command
    from alembic.config import Config
    engine = sa.create_engine(sync_url)
    with engine.begin() as conn:
        _require_inherited_owner_membership(conn)
        state = resume_gate(conn, resume_from) if resume_from else gate(conn, after_prepare=True)
        record = read_record(conn)
        # every run that can commit needs a usable restore point. A stale preparation is aborted and repeated; a
        # stale resume states a new one (the original stays on record).
        point = {}
        if resume_from and new_restore_point:
            point["resume_restore_point"] = parse_restore_point(new_restore_point)
        elif resume_from:
            parse_restore_point(record.get("resume_restore_point") or record["restore_point"])
        else:
            parse_restore_point(record["restore_point"])
        conv._prove_managed_migration_identity(conn, admin_role)
    os.environ.setdefault("DB_MIGRATION_LOCK_TIMEOUT", DEFAULT_LOCK_TIMEOUT)
    os.environ["DB_MIGRATION_ROLE"] = OWNER_ROLE
    os.environ["DB_APP_ROLE"] = APP_ROLE
    os.environ["DB_MIGRATION_ADVISORY_KEY"] = CHAIN_KEY
    os.environ["DB_MIGRATION_OPERATION_ID"] = record["operation_id"]
    print(f"operation: {record['operation_id']}")
    print(f"recorded restore point: {record['restore_point']}")
    print(f"chain: {state['current']} -> {state['head']} ({len(state['pending'])} pending: {state['pending']})")
    print(f"lock_timeout for the chain: {os.environ['DB_MIGRATION_LOCK_TIMEOUT']}")
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", conv._alembic_url(sync_url).replace("%", "%%"))
    # resume accepts only MIGRATING or STOPPED, so the chain must not start unless this is on record
    operation = record["operation_id"]
    resumable = ("PREPARED", "MIGRATING", "STOPPED")
    _set_state(engine, "MIGRATING", operation, resumable, required=True, stopped_at=None, failure=[], **point)
    # alembic/env.py compares this again on the writing connection, under its lock
    os.environ["DB_MIGRATION_EXPECTED_CURRENT"] = state["current"]
    with conv._alembic_environment(sync_url):
        try:
            command.upgrade(config, state["head"])
        except BaseException as error:
            with engine.connect() as conn:
                stopped = _versions(conn)
            _set_state(engine, "STOPPED", operation, ("MIGRATING",),
                       stopped_at=stopped[0] if stopped[0] != START_REVISION else None, failure=[type(error).__name__])
            raise
        try:
            with engine.connect() as conn:
                verify_chain_result(conn)
            os.environ["DB_MIGRATION_EXPECTED_CURRENT"] = state["head"]
            command.upgrade(config, state["head"])
            with engine.connect() as conn:
                verify_chain_result(conn)
        except BaseException as error:
            _set_state(engine, "VERIFICATION_FAILED", operation, ("MIGRATING",), failure=[str(error)[:500]])
            raise
    _set_state(engine, "MIGRATED", operation, ("MIGRATING",))
    print(f"second upgrade head: NO-OP (version={state['head']}, heads=1, pending=0)")


def verify_runtime_privileges(conn, removed=()):
    """The application's effective rights after FINALIZE. Read-only; raises on any difference."""
    _check_roles(conn)
    owners = _owners(conn)
    problems = []
    owner_owned = {t for t, o in owners.items() if o == OWNER_ROLE}
    expected = PROTECTED_TABLES & set(owners)
    if owner_owned != expected:
        problems.append(f"{OWNER_ROLE} ownership differs: {sorted(owner_owned ^ expected)}")
    stray = _stray_column_grants(conn)
    if stray:
        problems.append(f"{APP_ROLE} holds column grant(s) beyond the expected set: {stray}")
    writers = _foreign_writers(conn)
    if writers:
        problems.append(f"other login(s) hold write rights on protected tables: {writers}")
    secured = _row_security(conn)
    if secured:
        problems.append(f"row-level security is enabled on {secured}")
    column_updates = {**HEAD_COLUMN_UPDATES, **TARGET_COLUMN_UPDATES.get(_pinned_target(), {})}
    if not conn.execute(text("select has_schema_privilege(:a,'public','USAGE')"), {"a": APP_ROLE}).scalar():
        problems.append(f"{APP_ROLE} lacks USAGE on schema public")
    for table in sorted(owners):
        held = _app_table_privileges(conn, table)
        if table in PROTECTED_TABLES:
            wanted = {"SELECT"} if table in PROTECTED_READ_ONLY else {"SELECT", "INSERT"}
            if table in PROTECTED_UPDATABLE:
                wanted = wanted | {"UPDATE"}
            problems += [f"{APP_ROLE} holds {p} on protected table {table}" for p in sorted(held - wanted)]
            columns = _app_column_updates(conn, table)
            if columns != set(column_updates.get(table, ())):
                problems.append(f"column updates on {table} are {sorted(columns)}")
        else:
            wanted = {"SELECT", "INSERT", "UPDATE", "DELETE"}
        problems += [f"{APP_ROLE} lacks {p} on {table}" for p in sorted(wanted - held)]
    for kind, statement in (
            # CASE keeps the privilege function from being evaluated on other kinds of relation
            ("SELECT on view", text("select relname from pg_class where relnamespace='public'::regnamespace and "
                                    "case when relkind='v' then not has_table_privilege(:a, oid, 'SELECT') end")),
            ("USAGE on sequence", text("select relname from pg_class where relnamespace='public'::regnamespace and "
                                       "case when relkind='S' then not has_sequence_privilege(:a, oid, 'USAGE') end")),
            ("EXECUTE on function", text(
                "select proname from pg_proc p where pronamespace='public'::regnamespace "
                "and prorettype <> 'trigger'::regtype and not has_function_privilege(:a, p.oid, 'EXECUTE') "
                "and not exists (select 1 from pg_depend d where d.objid = p.oid and d.deptype = 'e')"))):
        lacking = conn.execute(statement, {"a": APP_ROLE}).scalars().all()
        if lacking:
            problems.append(f"{APP_ROLE} lacks {kind}: {sorted(lacking)}")
    still = sorted({key for key in removed if _grant_held(conn, key)} | set(_never_effective(conn)))
    if still:
        problems.append(f"temporary grant(s) still held by {OWNER_ROLE}: {still}")
    if problems:
        raise SystemExit("REFUSED (post-finalize verification, nothing was changed): " + "; ".join(problems))
    print(f"post-finalize verification: {len(owners)} tables checked, exact rights on {len(owner_owned)} protected "
          f"tables, temporary grants removed={list(removed)}.")


class _SameTransaction:
    """Lets conv.finalize_ownership run inside the caller's transaction instead of committing its own."""

    def __init__(self, conn):
        self._conn = conn

    def begin(self):
        return contextlib.nullcontext(self._conn)


def finalize(engine, become_role=None):
    """One transaction: a failed verification leaves ownership and grants as they were and is recorded."""
    operation = None
    try:
        with engine.begin() as conn:
            conv._become(conn, become_role)
            conn.execute(_OWNER_LOCK_TIMEOUT)
            _hold_for_write(conn)
            rows = _versions(conn)
            heads = [_pinned_target()]
            if rows != heads:
                _refuse(f"FINALIZE requires the database at head {heads}; it is at {rows}. Ownership is left as it is "
                        "(abort at the start revision; otherwise resume or restore).")
            record = read_record(conn)
            if record is None or record["state"] == "ABORTED":
                _refuse("FINALIZE needs the PREPARE record of this run; there is none. Nothing was changed.")
            _require_recorded_target(record)
            operation = record["operation_id"]
            verify_chain_result(conn)       # fresh, inside this transaction, before any change
            conv.finalize_ownership(_SameTransaction(conn))
            for key in _grants_to_remove(conn, record["added"] if record["state"] != "FINALIZED" else ()):
                conn.execute(_TEMPORARY_GRANTS[key][4])
            verify_runtime_privileges(conn, sorted(set(record["added"]) | set(NEVER_BEFORE_PREPARE)))
            record.update(state="FINALIZED", failure=[], stopped_at=None)
            _write_record(conn, record)
    except SystemExit as failure:
        if str(failure).startswith(("FAILED (post-chain", "REFUSED (post-finalize", "REFUSED (finalize ownership")):
            _set_state(engine, "VERIFICATION_FAILED", operation, ("MIGRATING", "STOPPED", "MIGRATED",
                                                                    "VERIFICATION_FAILED"),
                       become_role=become_role, failure=[str(failure)[:500]])
        raise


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
    ap.add_argument("--target-revision", help=f"every step but ABORT: where the chain goes, one of {list(TARGETS)}")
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
    # never inferred, and checked before anything else: a missing revision must not select the start gate
    if args.managed_resume and args.expected_current not in RESUME_REVISIONS:
        _refuse(f"--managed-resume needs --expected-current, one of {list(RESUME_REVISIONS)}.")
    if args.expected_current and not args.managed_resume:
        _refuse("--expected-current only applies to --managed-resume.")
    if not args.abort_prepare:          # ABORT only returns a database that is still at the start revision
        _require_stated_target(args.target_revision)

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
            managed_migrate(sync_url, args.admin_role, resume_from=args.expected_current,
                            new_restore_point=args.restore_point or None)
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

"""Let the runtime role record the delivery snapshot date, and nothing else, on an intake.

Revision ID: 20261207_intake_snapshot_writer
Revises: 20261205_usps_call_quota
Create Date: 2026-12-07

REVISION ID LENGTH: alembic_version.version_num is VARCHAR(32); this id is 31 characters.

WHY
  `snapshot_date.record_snapshot_date` (the operator snapshot-date route and the
  registration path in the delivery worker) writes four or five keys into
  `rce_source_intakes.source_metadata`. 20260828_area1_privilege_correction revoked
  table-level UPDATE on `rce_source_intakes` from DB_APP_ROLE and granted back at most
  UPDATE(status), so under the documented grants every one of those writes was refused
  (the registration path swallowed the error and went on without a date).

WHAT IT CHANGES (existing table, no data change)
  1. GRANT UPDATE (source_metadata) ON rce_source_intakes TO DB_APP_ROLE. Column-level:
     no other column becomes writable, and no DELETE/TRUNCATE.
  2. A BEFORE UPDATE OF source_metadata trigger that refuses, for every caller that is
     not the table owner (or a member of the owner role, or a superuser), any change to
     `source_metadata` other than the snapshot-date keys below. The receipt evidence and
     every other key recorded at intake stay immutable for the application, including
     for any login that inherits the runtime role. The owner (migrations, operator
     scripts run as the owner) is not constrained by it.

PREREQUISITES (the upgrade REFUSES otherwise)
  * Run as the owner of rce_source_intakes (creating a trigger needs ownership); the
    managed Production path runs the chain as the owner role.
  * DB_APP_ROLE must NOT own rce_source_intakes, nor be a member of its owner. The guard
    exempts the owner, so on a database where the runtime role still owns the table
    (the legacy state 20260828_area1_privilege_correction leaves in place) it would be
    inert and the grant meaningless. Finish the ownership transfer first.

DEPLOY ORDER
  Migrate BEFORE deploying code that relies on it. The registration path swallows a
  refused snapshot write (the delivery goes on with no date), so code running ahead of
  this migration fails silently, not loudly.

MERGE ORDER
  Merging this moves the Alembic head under #291 (the managed Production migration
  path). Do not merge before the Production migration to the current head is verified.

DOWNGRADE
  Revokes the column-level UPDATE on source_metadata from every role that holds it
  (read from the catalogue, so a changed DB_APP_ROLE cannot leave the original grantee
  with an unguarded grant), then drops the trigger and the function. Snapshot dates already
  recorded stay in place (they are data, not schema).
"""
from __future__ import annotations

import os

from alembic import op

revision = "20261207_intake_snapshot_writer"
down_revision = "20261205_usps_call_quota"
branch_labels = None
depends_on = None

TABLE = "rce_source_intakes"
COLUMN = "source_metadata"
FUNCTION = "rce_source_intakes_runtime_metadata_guard"
TRIGGER = "trg_rce_source_intakes_runtime_metadata_guard"

#: The only keys the runtime role may add, change or remove. Mirrors
#: app/tefca_registry/rce/snapshot_date.py (pinned by a test).
SNAPSHOT_KEYS = (
    "snapshot_date",
    "snapshot_date_basis",
    "snapshot_date_recorded_by",
    "snapshot_date_recorded_at",
    "snapshot_date_recorded_via",
)


def _app_role() -> str:
    role = os.getenv("DB_APP_ROLE", "").strip()
    if op.get_context().as_sql:
        return role or "docuaction_app"
    if not role:
        raise RuntimeError("DB_APP_ROLE is not set. This migration grants a runtime privilege on "
                           f"{TABLE}.{COLUMN} to a named application role and refuses to guess which.")
    if not role.replace("_", "").isalnum():
        raise RuntimeError(f"DB_APP_ROLE {role!r} is not a plain role name")
    return role


def _keys_array() -> str:
    return "ARRAY[" + ", ".join(f"'{k}'" for k in SNAPSHOT_KEYS) + "]::text[]"


#: The trigger function. It names no role: every caller that is not the table
#: owner (or a member of the owner role, or a superuser) is held to the snapshot
#: keys, so a login that merely INHERITS the runtime role's grant, or a role
#: granted later, is constrained exactly as the runtime role is. search_path is
#: pinned to pg_catalog and every call is qualified, so no object in a writable
#: schema can stand in for a built-in.
FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION public.{FUNCTION}() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $guard$
DECLARE
    owner_oid pg_catalog.oid;
BEGIN
    SELECT c.relowner INTO owner_oid FROM pg_catalog.pg_class c WHERE c.oid = TG_RELID;
    IF NOT pg_catalog.pg_has_role(current_user, owner_oid, 'USAGE')
       AND (COALESCE(OLD.{COLUMN}, '{{}}'::pg_catalog.jsonb) OPERATOR(pg_catalog.-) {_keys_array()})
           IS DISTINCT FROM
           (COALESCE(NEW.{COLUMN}, '{{}}'::pg_catalog.jsonb) OPERATOR(pg_catalog.-) {_keys_array()}) THEN
        RAISE EXCEPTION '{TABLE}.{COLUMN}: only the snapshot-date keys may be changed by a non-owner'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END
$guard$"""


def _refuse_if_app_role_owns_sql(role: str) -> str:
    """A DO block (works online and in --sql output) that refuses the upgrade when the
    runtime role owns the table or is a member of its owner: the guard would be inert."""
    return f"""
DO $owner$
BEGIN
    IF pg_catalog.pg_has_role('{role}',
            (SELECT c.relowner FROM pg_catalog.pg_class c WHERE c.oid = 'public.{TABLE}'::pg_catalog.regclass),
            'USAGE') THEN
        RAISE EXCEPTION 'REFUSED: runtime role {role} owns public.{TABLE} (or is a member of its owner); '
            'the snapshot-key guard would not apply to it. Transfer ownership first.';
    END IF;
END
$owner$"""


#: Downgrade removes EVERY column-level UPDATE on source_metadata held by anyone but
#: the owner -- PUBLIC included, and grants made by other grantors (revoked with
#: CASCADE from the owner's grant they derive from) -- reading the grantees from the
#: catalogue, not from DB_APP_ROLE (which may have changed since the upgrade). It
#: then ASSERTS none remain; only after that is the guard dropped.
REVOKE_ALL_COLUMN_GRANTS_SQL = f"""
DO $revoke$
DECLARE
    tbl pg_catalog.oid := 'public.{TABLE}'::pg_catalog.regclass;
    owner_oid pg_catalog.oid;
    grantee_spec text;
    remaining int;
BEGIN
    SELECT c.relowner INTO owner_oid FROM pg_catalog.pg_class c WHERE c.oid = tbl;
    FOR grantee_spec IN
        SELECT DISTINCT CASE WHEN acl.grantee = 0 THEN 'PUBLIC'
                             ELSE pg_catalog.quote_ident(r.rolname) END
        FROM pg_catalog.pg_attribute a
        CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) acl
        LEFT JOIN pg_catalog.pg_roles r ON r.oid = acl.grantee
        WHERE a.attrelid = tbl AND a.attname = '{COLUMN}'
          AND acl.privilege_type = 'UPDATE' AND acl.grantee <> owner_oid
    LOOP
        EXECUTE 'REVOKE UPDATE ({COLUMN}) ON public.{TABLE} FROM ' || grantee_spec || ' CASCADE';
    END LOOP;
    SELECT pg_catalog.count(*) INTO remaining
    FROM pg_catalog.pg_attribute a
    CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) acl
    WHERE a.attrelid = tbl AND a.attname = '{COLUMN}'
      AND acl.privilege_type = 'UPDATE' AND acl.grantee <> owner_oid;
    IF remaining > 0 THEN
        RAISE EXCEPTION 'REFUSED (downgrade): % column-level UPDATE grant(s) on {TABLE}.{COLUMN} '
            'remain (another grantor?); the guard is kept. Revoke them as their grantor first.', remaining;
    END IF;
END
$revoke$"""


def upgrade() -> None:
    role = _app_role()
    op.execute(_refuse_if_app_role_owns_sql(role))
    op.execute(FUNCTION_SQL)
    op.execute(f"CREATE TRIGGER {TRIGGER} BEFORE UPDATE OF {COLUMN} ON public.{TABLE} "
               f"FOR EACH ROW EXECUTE FUNCTION public.{FUNCTION}()")
    op.execute(f'GRANT UPDATE ({COLUMN}) ON public.{TABLE} TO "{role}"')


def downgrade() -> None:
    # Revoke and verify first, then drop the guard: no moment where a grant exists unguarded.
    op.execute(REVOKE_ALL_COLUMN_GRANTS_SQL)
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON public.{TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS public.{FUNCTION}()")

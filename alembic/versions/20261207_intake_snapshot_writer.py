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

PREREQUISITE
  Run as the owner of rce_source_intakes (creating a trigger needs ownership); the
  managed Production path runs the chain as the owner role.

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
#: granted later, is constrained exactly as the runtime role is.
FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION {FUNCTION}() RETURNS trigger
LANGUAGE plpgsql AS $guard$
DECLARE
    owner_oid oid;
BEGIN
    SELECT relowner INTO owner_oid FROM pg_class WHERE oid = TG_RELID;
    IF NOT pg_has_role(current_user, owner_oid, 'USAGE')
       AND (COALESCE(OLD.{COLUMN}, '{{}}'::jsonb) - {_keys_array()})
           IS DISTINCT FROM (COALESCE(NEW.{COLUMN}, '{{}}'::jsonb) - {_keys_array()}) THEN
        RAISE EXCEPTION '{TABLE}.{COLUMN}: only the snapshot-date keys may be changed by a non-owner'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END
$guard$"""

#: Downgrade revokes the COLUMN-level UPDATE on source_metadata from every role
#: that holds one now (read from the catalogue), not from whatever DB_APP_ROLE
#: says at downgrade time: if the setting changed in between, the original
#: grantee must not keep unrestricted updates once the trigger is gone.
#: Table-level privileges are untouched (none on this table includes UPDATE).
REVOKE_ALL_COLUMN_GRANTS_SQL = f"""
DO $revoke$
DECLARE
    grantee_name text;
BEGIN
    FOR grantee_name IN
        SELECT DISTINCT r.rolname
        FROM pg_attribute a
        CROSS JOIN LATERAL aclexplode(a.attacl) acl
        JOIN pg_roles r ON r.oid = acl.grantee
        WHERE a.attrelid = '{TABLE}'::regclass AND a.attname = '{COLUMN}'
          AND acl.privilege_type = 'UPDATE'
          AND acl.grantee <> (SELECT relowner FROM pg_class WHERE oid = '{TABLE}'::regclass)
    LOOP
        EXECUTE format('REVOKE UPDATE ({COLUMN}) ON {TABLE} FROM %I', grantee_name);
    END LOOP;
END
$revoke$"""


def upgrade() -> None:
    role = _app_role()
    op.execute(FUNCTION_SQL)
    op.execute(f"CREATE TRIGGER {TRIGGER} BEFORE UPDATE OF {COLUMN} ON {TABLE} "
               f"FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()")
    op.execute(f'GRANT UPDATE ({COLUMN}) ON {TABLE} TO "{role}"')


def downgrade() -> None:
    # Revoke first, then drop the guard: no moment where a grant exists unguarded.
    op.execute(REVOKE_ALL_COLUMN_GRANTS_SQL)
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {FUNCTION}()")

"""IQVIA FLG-07 per-record advisory outcome table (append-only).

Revision ID: 20261130_iqvia_flg07_outcome
Revises: 20261127_rce_record_sam_screen
Create Date: 2026-11-30

REVISION ID LENGTH: alembic_version.version_num is VARCHAR(32); this id is 28 characters.

WHAT IT ADDS
  iqvia_flg07_record_outcome: one row per (snapshot, delivery record, run) FLG-07 outcome -- MATCHED /
  MISSING_IDENTIFIER / NOT_FOUND / AMBIGUOUS / PROCESSING_ERROR on the record's SUBMITTED NPI, the count of HCO
  records carrying it (never IQVIA content), the masked submitted value, snapshot provenance and run id. CHECK
  constraints pin determination to 'AUTOMATED_CANDIDATE_NOT_CONFIRMED', affects_verification to false and
  requires_analyst_review to true. UNIQUE (source_snapshot_id, source_record_id, run_id) makes re-sent pages
  idempotent. A trigger rejects UPDATE and DELETE.

SAFETY
  Additive only: one table, one function, one trigger, two indexes, GRANT SELECT, INSERT to DB_APP_ROLE. No
  existing object is altered. downgrade() refuses on a populated table: retained outcomes are evidence.
"""
from __future__ import annotations

import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "20261130_iqvia_flg07_outcome"
down_revision = "20261127_rce_record_sam_screen"
branch_labels = None
depends_on = None

TABLE = "iqvia_flg07_record_outcome"


def _app_role() -> str:
    role = os.getenv("DB_APP_ROLE", "").strip()
    if op.get_context().as_sql:
        return role or "docuaction_app"
    if not role:
        raise RuntimeError("DB_APP_ROLE is not set. This migration grants runtime privileges on "
                           f"{TABLE} to a named application role and refuses to guess which role that is.")
    return role


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("source_snapshot_id", pg.UUID(as_uuid=True),
                  sa.ForeignKey("source_snapshot.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("root_snapshot_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("snapshot_sha256_prefix", sa.String(12), nullable=False),
        sa.Column("source_intake_id", pg.UUID(as_uuid=True),
                  sa.ForeignKey("rce_source_intakes.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_record_id", pg.UUID(as_uuid=True),
                  sa.ForeignKey("rce_source_records.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("line_number", sa.Integer(), nullable=False),
        sa.Column("entity_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("outcome", sa.String(24), nullable=False),
        sa.Column("identifier_basis", pg.JSONB(), nullable=False),
        sa.Column("hco_record_count", sa.Integer(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("determination", sa.String(40), nullable=False,
                  server_default=sa.text("'AUTOMATED_CANDIDATE_NOT_CONFIRMED'")),
        sa.Column("requires_analyst_review", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("affects_verification", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_by", sa.String(320), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("source_snapshot_id", "source_record_id", "run_id",
                            name="uq_iqvia_flg07_snapshot_record_run"),
        sa.CheckConstraint("affects_verification = false", name="ck_iqvia_flg07_not_verification"),
        sa.CheckConstraint("requires_analyst_review = true", name="ck_iqvia_flg07_needs_review"),
        sa.CheckConstraint("determination = 'AUTOMATED_CANDIDATE_NOT_CONFIRMED'", name="ck_iqvia_flg07_determination"),
        sa.CheckConstraint("outcome IN ('MATCHED','MISSING_IDENTIFIER','NOT_FOUND','AMBIGUOUS','PROCESSING_ERROR')",
                           name="ck_iqvia_flg07_outcome"),
    )
    op.create_index("ix_iqvia_flg07_run", TABLE, ["run_id", "source_intake_id", "line_number"])
    op.create_index("ix_iqvia_flg07_record", TABLE, ["source_record_id", "created_at"])
    op.execute("""
        CREATE FUNCTION iqvia_flg07_record_outcome_append_only() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'iqvia_flg07_record_outcome is append-only';
        END; $$ LANGUAGE plpgsql
    """)
    op.execute(f"""
        CREATE TRIGGER trg_iqvia_flg07_append_only BEFORE UPDATE OR DELETE ON {TABLE}
        FOR EACH ROW EXECUTE FUNCTION iqvia_flg07_record_outcome_append_only()
    """)
    op.execute(f'GRANT SELECT, INSERT ON "{TABLE}" TO "{_app_role()}"')


def downgrade() -> None:
    # Lock first so no row can be inserted between the emptiness check and the drop.
    op.execute(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")
    populated = op.get_bind().execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM {TABLE} LIMIT 1)")).scalar()
    if populated:
        raise RuntimeError(f"{TABLE} holds retained advisory outcomes; this downgrade refuses to drop it.")
    op.execute(f"DROP TRIGGER IF EXISTS trg_iqvia_flg07_append_only ON {TABLE}")
    op.execute("DROP FUNCTION IF EXISTS iqvia_flg07_record_outcome_append_only()")
    op.drop_table(TABLE)

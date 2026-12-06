"""USPS shared call budget: one state row per USPS API product.

Revision ID: 20261205_usps_call_quota
Revises: 20261130_iqvia_flg07_outcome
Create Date: 2026-12-05

REVISION ID LENGTH: alembic_version.version_num is VARCHAR(32); this id is 24 characters.

WHAT IT ADDS
  usps_call_quota: the times of the USPS calls granted in the last hour, per API product ('addresses',
  'oauth'), and a time before which USPS asked not to be called (a Retry-After). It is what lets every worker
  and instance on this database share ONE call budget (review finding S-07, 2026-12-05). At most a few rows; the
  rows are rewritten in place and never accumulate, so there is nothing to clean up.

  It holds no address, no credential, no token and no response. It is operating state, not evidence.

NOTHING READS OR WRITES IT UNLESS USPS_SHARED_QUOTA IS ON (app/tefca_registry/usps_quota.py). The default is
off, and with it off the application behaves exactly as it did before this revision.

SAFETY
  Additive only: one table, GRANT SELECT, INSERT, UPDATE to DB_APP_ROLE. No existing object is altered, no
  trigger, no foreign key, no sequence. The application gets no DELETE: it never needs one. (That is for
  consistency with the other grant-only tables, not a control: UPDATE can already empty a row.)

  downgrade() drops the table. The rows are rate-limit state that rebuilds itself within an hour, so there is
  nothing to retain. With the table gone and the flag on, the application makes no USPS call (it fails closed).

NO MODEL: the table is deliberately absent from the SQLAlchemy metadata, because startup runs
`Base.metadata.create_all` and a model would have the application create it outside this chain.
"""
from __future__ import annotations

import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "20261205_usps_call_quota"
down_revision = "20261130_iqvia_flg07_outcome"
branch_labels = None
depends_on = None

TABLE = "usps_call_quota"
#: Keep equal to app.tefca_registry.usps_quota.SHARED_LIMIT_MAX.
MAX_CALL_TIMES = 1000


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
        sa.Column("product", sa.String(32), primary_key=True),
        sa.Column("call_times", pg.ARRAY(sa.DateTime(timezone=True)), nullable=False,
                  server_default=sa.text("'{}'::timestamptz[]")),
        sa.Column("blocked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("product ~ '^[a-z0-9_:-]{1,32}$'", name="ck_usps_call_quota_product"),
        sa.CheckConstraint(f"cardinality(call_times) <= {MAX_CALL_TIMES}", name="ck_usps_call_quota_size"),
    )
    op.execute(f'GRANT SELECT, INSERT, UPDATE ON "{TABLE}" TO "{_app_role()}"')


def downgrade() -> None:
    op.drop_table(TABLE)

"""score_weight_version schema: table, one-active partial unique index, checks.

Revision ID: a1sww001schema
Revises:
Create Date: 2026-12-04
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "a1sww001schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "score_weight_version",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("org_id", UUID(as_uuid=True), nullable=False),
        sa.Column("site_id", UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("version_no", sa.Integer, nullable=False),
        sa.Column("weights", JSONB, nullable=False),
        sa.Column("thresholds", JSONB, nullable=False),
        sa.Column("missing_policy", sa.String(16), nullable=False, server_default="neutral"),
        sa.Column("status", sa.String(20), nullable=False, server_default="candidate"),
        sa.Column("calibration_run_id", UUID(as_uuid=True), nullable=True),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("submitted_by", sa.String(64), nullable=True),
        sa.Column("approved_by", sa.String(64), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rollback_of", UUID(as_uuid=True), nullable=True),
        sa.UniqueConstraint("org_id", "kind", "version_no", name="uq_score_weight_version_org_kind_no"),
        sa.CheckConstraint("kind IN ('health','match')", name="ck_sww_kind"),
        sa.CheckConstraint(
            "status IN ('candidate','shadow','pending_approval','approved','active','retired','rejected')",
            name="ck_sww_status",
        ),
        sa.CheckConstraint(
            "missing_policy IN ('neutral','exclude','zero')", name="ck_sww_missing_policy"
        ),
        sa.CheckConstraint("version_no >= 1", name="ck_sww_version_no_positive"),
        sa.CheckConstraint(
            "status <> 'active' OR effective_at IS NOT NULL",
            name="ck_sww_active_needs_effective_at",
        ),
        sa.CheckConstraint(
            "status NOT IN ('approved','active','retired') "
            "OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="ck_sww_approved_needs_approver",
        ),
    )
    # AC1: one active row per (org, kind). Partial unique index, soft-delete aware.
    op.create_index(
        "uq_score_weight_version_one_active",
        "score_weight_version",
        ["org_id", "kind"],
        unique=True,
        postgresql_where=sa.text("status = 'active' AND deleted_at IS NULL"),
    )
    op.create_index(
        "ix_sww_org_kind_status", "score_weight_version", ["org_id", "kind", "status"]
    )


def downgrade() -> None:
    op.drop_index("ix_sww_org_kind_status", table_name="score_weight_version")
    op.drop_index("uq_score_weight_version_one_active", table_name="score_weight_version")
    op.drop_table("score_weight_version")

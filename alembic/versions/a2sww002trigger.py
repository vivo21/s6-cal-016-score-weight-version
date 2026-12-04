"""Immutability trigger: weights/thresholds are read-only from `approved` on.

The ORM guard gives friendly errors; this trigger gives real ones — an
out-of-band UPDATE from psql or another service hits SQLSTATE 23514.
Status transitions are untouched: they change status/effective_at/approvers,
never the payload columns.

Revision ID: a2sww002trigger
Revises: a1sww001schema
Create Date: 2026-12-04
"""
from __future__ import annotations

from alembic import op

revision = "a2sww002trigger"
down_revision = "a1sww001schema"
branch_labels = None
depends_on = None


TRIGGER_FN = """
CREATE OR REPLACE FUNCTION sww_immutable_after_approved() RETURNS trigger AS $$
BEGIN
    IF (OLD.status IN ('approved','active','retired')) AND
       (NEW.weights IS DISTINCT FROM OLD.weights OR NEW.thresholds IS DISTINCT FROM OLD.thresholds) THEN
        RAISE EXCEPTION 'score_weight_version %: weights and thresholds are read-only once approved', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    op.execute(TRIGGER_FN)
    op.execute(
        """
        CREATE TRIGGER trg_sww_immutable_after_approved
        BEFORE UPDATE ON score_weight_version
        FOR EACH ROW EXECUTE FUNCTION sww_immutable_after_approved();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_sww_immutable_after_approved ON score_weight_version;")
    op.execute("DROP FUNCTION IF EXISTS sww_immutable_after_approved();")

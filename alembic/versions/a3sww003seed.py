"""Import existing module weight configuration as version 1 (active).

The seed document is score_weights/seed_weights.json (validated by
score_weights.seed.load_seed before insert). Health row carries the weights
named in the ticket: 30, 25, 20, 15, 10.

Revision ID: a3sww003seed
Revises: a2sww002trigger
Create Date: 2026-12-04
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "a3sww003seed"
down_revision = "a2sww002trigger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    import json

    from score_weights.seed import load_seed

    doc = load_seed()
    org = doc["default_org_id"]
    conn = op.get_bind()
    per_kind: dict[str, int] = {}
    for v in doc["versions"]:
        kind = v["kind"]
        per_kind[kind] = per_kind.get(kind, 0) + 1
        conn.execute(
            sa.text(
                "insert into score_weight_version "
                "(org_id, kind, version_no, weights, thresholds, missing_policy, status, "
                " effective_at, submitted_by, created_by, approved_by, approved_at) "
                "values (cast(:org as uuid), :kind, :no, cast(:w as jsonb), cast(:t as jsonb), "
                "        :mp, 'active', now(), 'seed-migration', 'seed-migration', 'seed-migration', now())"
            ),
            {
                "org": org,
                "kind": kind,
                "no": per_kind[kind],
                "w": json.dumps(v["weights"]),
                "t": json.dumps(v["thresholds"]),
                "mp": v["missing_policy"],
            },
        )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text("delete from score_weight_version where created_by = 'seed-migration'")
    )

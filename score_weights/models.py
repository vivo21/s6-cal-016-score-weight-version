"""score_weight_version — health & match weight versioning (ticket S6-CAL-016).

One table registers every weight/threshold version for the health score and the
match modules. The invariants the ticket cares about live in the database, not in
application code:
  * exactly one active version per (org, kind): partial UNIQUE index
  * weights/thresholds frozen from `approved` onward: DB trigger + ORM guard
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

KINDS = ("health", "match")
STATUSES = ("candidate", "shadow", "pending_approval", "approved", "active", "retired", "rejected")
MISSING_POLICIES = ("neutral", "exclude", "zero")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class ScoreWeightVersion(Base):
    __tablename__ = "score_weight_version"
    __table_args__ = (
        UniqueConstraint("org_id", "kind", "version_no", name="uq_score_weight_version_org_kind_no"),
        # AC1's enforcement point: a second active row for the same org+kind cannot
        # be inserted by ANY path — service, psql, or a racing transaction.
        Index(
            "uq_score_weight_version_one_active",
            "org_id",
            "kind",
            unique=True,
            postgresql_where=text("status = 'active' AND deleted_at IS NULL"),
        ),
        CheckConstraint(f"kind IN {KINDS!r}", name="ck_sww_kind"),
        CheckConstraint(f"status IN {STATUSES!r}", name="ck_sww_status"),
        CheckConstraint(f"missing_policy IN {MISSING_POLICIES!r}", name="ck_sww_missing_policy"),
        CheckConstraint("version_no >= 1", name="ck_sww_version_no_positive"),
        # active rows must say when they took effect
        CheckConstraint(
            "status <> 'active' OR effective_at IS NOT NULL",
            name="ck_sww_active_needs_effective_at",
        ),
        # approved-and-beyond rows must name who approved
        CheckConstraint(
            "status NOT IN ('approved','active','retired') OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="ck_sww_approved_needs_approver",
        ),
        Index("ix_sww_org_kind_status", "org_id", "kind", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    # platform business columns
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    site_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now(), onupdate=utcnow
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # health: ordered list of 5 ints summing to 100 (positional: activity, engagement,
    # response, transactions, tenure — README documents the order).
    # match: object of feature -> integer weight.
    weights: Mapped[list | dict] = mapped_column(JSONB, nullable=False)
    # health: {active_min, silent_max, silent_days}; match: {min_display_score}
    thresholds: Mapped[dict] = mapped_column(JSONB, nullable=False)
    missing_policy: Mapped[str] = mapped_column(String(16), nullable=False, default="neutral")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="candidate")
    calibration_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submitted_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # set when this row was created as the rollback of another version
    rollback_of: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

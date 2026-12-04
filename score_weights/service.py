"""Version lifecycle: numbering, status machine, activation switch, rollback.

Rules implemented here (and backed by DB constraints):
  * version_no unique per (org, kind), allocated under a pg advisory xact lock
    so concurrent publishes get n and n+1 instead of colliding;
  * one active per (org, kind) — the partial unique index is the judge; this
    layer turns the IntegrityError into ActiveConflict;
  * activate swaps in ONE transaction: retire old active, activate new, publish.
    Outside readers see either the old row or the new row, never zero, never two.
"""
from __future__ import annotations

import uuid

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .guards import ValidationError, validate_thresholds, validate_weights
from .models import MISSING_POLICIES, ScoreWeightVersion, utcnow
from .reader import publish_switch

# candidate/shadow/pending_approval -> submit -> pending_approval
# pending_approval -> approve -> approved; reject -> rejected
# approved -> activate -> active (retires the previous active in the same tx)
# active -> retire -> retired
TERMINAL = ("retired", "rejected")


class ActiveConflict(RuntimeError):
    """A second active version for the same org+kind was attempted."""


class TransitionError(RuntimeError):
    pass


def _next_version_no(session: Session, org_id: str, kind: str) -> int:
    """Advisory-lock the (org, kind) counter for this transaction, then max+1.

    Soft-deleted numbers still count: a recycled version_no would silently make
    old cache entries and audit trails ambiguous.
    """
    session.execute(
        text("select pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"sww:{org_id}:{kind}"},
    )
    cur = session.execute(
        select(func.max(ScoreWeightVersion.version_no)).where(
            ScoreWeightVersion.org_id == uuid.UUID(str(org_id)),
            ScoreWeightVersion.kind == kind,
        )
    ).scalar()
    return (cur or 0) + 1


def create_version(
    session: Session,
    org_id: str,
    kind: str,
    weights: list | dict,
    thresholds: dict,
    *,
    missing_policy: str = "neutral",
    submitted_by: str,
    calibration_run_id: uuid.UUID | None = None,
    status: str = "candidate",
) -> ScoreWeightVersion:
    """Insert a new version (candidate by default). Numbers never reused."""
    if missing_policy not in MISSING_POLICIES:
        raise ValidationError("missing_policy", f"must be one of {MISSING_POLICIES}")
    validate_weights(kind, weights)
    validate_thresholds(kind, thresholds)
    if status not in ("candidate", "shadow", "pending_approval"):
        raise TransitionError(f"a new version cannot start as {status!r}")
    row = ScoreWeightVersion(
        org_id=uuid.UUID(str(org_id)),
        kind=kind,
        version_no=_next_version_no(session, org_id, kind),
        weights=weights,
        thresholds=thresholds,
        missing_policy=missing_policy,
        status=status,
        submitted_by=submitted_by,
        created_by=submitted_by,
        calibration_run_id=calibration_run_id,
    )
    session.add(row)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        if "uq_score_weight_version_one_active" in str(exc):
            raise ActiveConflict(str(exc)) from exc
        raise
    return row


def submit(session: Session, row: ScoreWeightVersion) -> ScoreWeightVersion:
    if row.status not in ("candidate", "shadow"):
        raise TransitionError(f"cannot submit from {row.status!r}")
    row.status = "pending_approval"
    return row


def approve(session: Session, row: ScoreWeightVersion, approved_by: str) -> ScoreWeightVersion:
    if row.status != "pending_approval":
        raise TransitionError(f"cannot approve from {row.status!r}")
    row.status = "approved"
    row.approved_by = approved_by
    row.approved_at = utcnow()
    return row


def reject(session: Session, row: ScoreWeightVersion, by: str) -> ScoreWeightVersion:
    if row.status not in ("candidate", "shadow", "pending_approval"):
        raise TransitionError(f"cannot reject from {row.status!r}")
    row.status = "rejected"
    row.approved_by = by  # records the decider, approved_at stays null
    return row


def get_active(session: Session, org_id: str, kind: str) -> ScoreWeightVersion | None:
    return session.execute(
        select(ScoreWeightVersion).where(
            ScoreWeightVersion.org_id == uuid.UUID(str(org_id)),
            ScoreWeightVersion.kind == kind,
            ScoreWeightVersion.status == "active",
            ScoreWeightVersion.deleted_at.is_(None),
        )
    ).scalar_one_or_none()


def activate(session: Session, row: ScoreWeightVersion, *, publish: bool = True) -> ScoreWeightVersion:
    """Retire the current active and make `row` active — one transaction.

    The partial unique index forbids two actives, so the retire UPDATE and the
    status UPDATE happen in the same flush; callers either see the old version
    or the new one, never a gap.
    """
    if row.status not in ("approved",):
        raise TransitionError(f"only approved versions can be activated (row is {row.status!r})")
    current = get_active(session, str(row.org_id), row.kind)
    if current is not None and current.id == row.id:
        return row  # already active, idempotent
    if current is not None:
        current.status = "retired"
        # Flush the retire UPDATE before the activate UPDATE. The mapper's
        # intra-flush write order is NOT guaranteed (the sibling rollback
        # mutant shows one ordering; removing this flush in activate() flips
        # it and hits the unique index): make retire-before-activate a
        # contract, not an accident. Same transaction still: outside sessions
        # see old-row or new-row, never both, never none.
        session.flush()
    row.status = "active"
    row.effective_at = utcnow()
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        if "uq_score_weight_version_one_active" in str(exc):
            raise ActiveConflict(str(exc)) from exc
        raise
    if publish:
        # publish_switch must run after the caller commits; the caller wraps
        # commit + this publish. Defer via the session's after_commit hook so
        # subscribers never load a row that failed to commit.
        from sqlalchemy import event

        def _pub(session_):
            publish_switch(str(row.org_id), row.kind, row.version_no)

        event.listen(session, "after_commit", lambda *a: _pub(session), once=True)
    return row


def rollback_to(session: Session, org_id: str, kind: str, target_version_no: int, by: str) -> ScoreWeightVersion:
    """Point-forward rollback: retire the current active, then INSERT a new
    active version copying the target's payload, with rollback_of set.

    History stays append-only (a rolled-back version keeps its status); a new
    version_no keeps caches and audit trails unambiguous. Retire-before-insert
    matters because the partial unique index cannot be DEFERRABLE.
    """
    current = get_active(session, org_id, kind)
    target = session.execute(
        select(ScoreWeightVersion).where(
            ScoreWeightVersion.org_id == uuid.UUID(str(org_id)),
            ScoreWeightVersion.kind == kind,
            ScoreWeightVersion.version_no == target_version_no,
            ScoreWeightVersion.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if target is None:
        raise KeyError(f"version {target_version_no} of kind {kind!r} not found")
    if target.status not in ("retired", "active", "approved"):
        raise TransitionError(f"cannot roll back to a {target.status!r} version")
    if current is not None and current.version_no == target_version_no:
        return current  # already on that version

    new = ScoreWeightVersion(
        org_id=uuid.UUID(str(org_id)),
        kind=kind,
        version_no=_next_version_no(session, org_id, kind),
        weights=target.weights,
        thresholds=target.thresholds,
        missing_policy=target.missing_policy,
        status="active",
        submitted_by=by,
        created_by=by,
        approved_by=by,
        approved_at=utcnow(),
        effective_at=utcnow(),
        rollback_of=target.id,
        calibration_run_id=target.calibration_run_id,
    )
    if current is not None:
        current.status = "retired"
        # Same reasoning as activate(): the retire UPDATE must land before the
        # INSERT of the new active row. (Observed mapper order here happens to
        # be UPDATE-then-INSERT even without this flush — that is luck, not
        # contract; the activate path flips it. Keep the explicit flush.)
        session.flush()
    session.add(new)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        if "uq_score_weight_version_one_active" in str(exc):
            raise ActiveConflict(str(exc)) from exc
        raise

    from sqlalchemy import event

    event.listen(session, "after_commit", lambda *a: publish_switch(org_id, kind, new.version_no), once=True)
    return new

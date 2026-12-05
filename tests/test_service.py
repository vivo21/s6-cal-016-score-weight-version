"""Lifecycle, immutability, rollback, validation — service + database together."""
from __future__ import annotations

import uuid

import pytest

from conftest import HEALTH_T, HEALTH_V, MATCH_T, MATCH_V, ORG, OTHER_ORG
from score_weights.guards import ImmutableAfterApproval, ValidationError
from score_weights.models import ScoreWeightVersion, utcnow
from score_weights.service import (
    ActiveConflict,
    TransitionError,
    activate,
    approve,
    create_version,
    get_active,
    reject,
    rollback_to,
    submit,
)


def _full_lifecycle(session, org=ORG, kind="health", weights=None, thresholds=None):
    v = create_version(session, org, kind, weights or list(HEALTH_V), thresholds or dict(HEALTH_T), submitted_by="cal")
    submit(session, v)
    approve(session, v, "boss")
    return v


# ── lifecycle / numbering ─────────────────────────────────────────────────────


def test_version_no_increments_per_org_kind_and_never_reuses(session, clean_rows):
    a = create_version(session, ORG, "health", HEALTH_V, HEALTH_T, submitted_by="u")
    b = create_version(session, ORG, "health", [40, 20, 15, 15, 10], HEALTH_T, submitted_by="u")
    assert (a.version_no, b.version_no) == (1, 2)
    c = create_version(session, ORG, "match", MATCH_V, MATCH_T, submitted_by="u")
    assert c.version_no == 1  # separate counter per kind
    d = create_version(session, OTHER_ORG, "health", HEALTH_V, HEALTH_T, submitted_by="u")
    assert d.version_no == 1  # separate counter per org


def test_candidate_shadow_pending_approval_are_not_active(session, clean_rows):
    v = create_version(session, ORG, "health", HEALTH_V, HEALTH_T, submitted_by="u", status="shadow")
    assert get_active(session, ORG, "health") is None
    submit(session, v)
    assert v.status == "pending_approval"
    with pytest.raises(TransitionError):
        activate(session, v)  # not approved yet
    approve(session, v, "boss")
    activate(session, v, publish=False)
    session.commit()
    assert get_active(session, ORG, "health").id == v.id


def test_activation_switch_is_atomic(seeded, engine):
    """A second connection sees exactly one active row throughout the switch."""
    from sqlalchemy.orm import sessionmaker

    S = sessionmaker(bind=engine, expire_on_commit=False)
    outer = S()
    v2 = create_version(outer, ORG, "health", [30, 30, 15, 15, 10], HEALTH_T, submitted_by="u")
    submit(outer, v2)
    approve(outer, v2, "boss")
    activate(outer, v2, publish=False)

    watcher = S()
    try:
        # before commit: watcher still sees seed v1 as the only active
        act = watcher.query(ScoreWeightVersion).filter_by(kind="health", status="active").all()
        assert [x.version_no for x in act] == [1]
        outer.commit()
        act = watcher.query(ScoreWeightVersion).filter_by(kind="health", status="active").all()
        assert [x.version_no for x in act] == [2]
        # and the retired one is history, not active
        assert watcher.query(ScoreWeightVersion).filter_by(kind="health", version_no=1).one().status == "retired"
    finally:
        watcher.close()
        outer.close()


def test_only_approved_can_activate(seeded, session):
    v = create_version(session, ORG, "health", [30, 30, 15, 15, 10], HEALTH_T, submitted_by="u")
    with pytest.raises(TransitionError):
        activate(session, v, publish=False)


def test_rollback_points_forward(session, clean_rows):
    """Retire v1, activate v2, then roll back to v1: v3 is a NEW active row that
    copies v1's payload and sets rollback_of -> v1. History is append-only."""
    v1 = _full_lifecycle(session)
    activate(session, v1, publish=False)
    session.commit()
    v2 = _full_lifecycle(session, weights=[40, 20, 15, 15, 10])
    activate(session, v2, publish=False)
    session.commit()

    v3 = rollback_to(session, ORG, "health", 1, by="ops")
    session.commit()
    assert v3.version_no == 3
    assert v3.status == "active"
    assert v3.weights == HEALTH_V and v3.thresholds == HEALTH_T
    assert str(v3.rollback_of) == str(v1.id)
    act = session.query(ScoreWeightVersion).filter_by(kind="health", status="active").all()
    assert [x.version_no for x in act] == [3]
    assert v1.status == "retired" and v2.status == "retired"  # statuses never rewound


def test_rollback_to_unknown_or_unrollbable_version(session, clean_rows):
    v1 = _full_lifecycle(session)
    activate(session, v1, publish=False)
    session.commit()
    with pytest.raises(KeyError):
        rollback_to(session, ORG, "health", 99, by="ops")
    r = reject(session, create_version(session, ORG, "health", [20, 20, 20, 20, 20], HEALTH_T, submitted_by="u"), "boss")
    session.commit()
    with pytest.raises(TransitionError):
        rollback_to(session, ORG, "health", r.version_no, by="ops")


# ── immutability (double-enforced) ───────────────────────────────────────────


def test_approved_payload_change_blocked_in_orm(seeded, session):
    v = get_active(session, ORG, "health")
    v.weights = [25, 25, 25, 15, 10]
    with pytest.raises(ImmutableAfterApproval) as exc:
        session.flush()
    assert "weights" in exc.value.fields
    session.rollback()


def test_approved_thresholds_change_blocked_in_orm(seeded, session):
    """Immutability covers BOTH payload columns — thresholds alone must be frozen."""
    v = get_active(session, ORG, "health")
    v.thresholds = {"active_min": 70, "silent_max": 30, "silent_days": 90}
    with pytest.raises(ImmutableAfterApproval) as exc:
        session.flush()
    assert "thresholds" in exc.value.fields
    session.rollback()


def test_approved_payload_change_blocked_in_database(seeded, engine):
    """Out-of-band writer (psql-style raw UPDATE) hits the trigger."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    with engine.begin() as conn:
        with pytest.raises(DBAPIError) as exc:
            conn.execute(
                text("update score_weight_version set weights = '[10,20,30,20,20]'::jsonb "
                     "where kind='health' and status='active'")
            )
        assert "read-only once approved" in str(exc.value)


def test_approved_thresholds_change_blocked_in_database(seeded, engine):
    """Trigger must guard thresholds too, not just weights."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    with engine.begin() as conn:
        with pytest.raises(DBAPIError) as exc:
            conn.execute(
                text("update score_weight_version set thresholds = "
                     "'{\"active_min\": 70, \"silent_max\": 30, \"silent_days\": 90}'::jsonb "
                     "where kind='health' and status='active'")
            )
        assert "read-only once approved" in str(exc.value)


def test_status_transitions_still_allowed_on_active_rows(seeded, session):
    """The guard is about payload, not lifecycle: retiring a row must work."""
    v = get_active(session, ORG, "health")
    v.status = "retired"
    session.flush()  # no ImmutableAfterApproval


def test_active_to_retired_payload_smuggle_blocked_in_orm(seeded, session):
    """A row LEAVING the protected set (active -> retired) must not get a free
    payload edit in the same flush — only checking the new status would."""
    v = get_active(session, ORG, "health")
    v.status = "retired"
    v.weights = [25, 25, 25, 15, 10]
    with pytest.raises(ImmutableAfterApproval):
        session.flush()
    session.rollback()


def test_approved_to_active_payload_smuggle_blocked_in_orm(seeded, engine):
    """A row ENTERING the protected set with a changed payload in one flush is
    caught by the was-status half of the guard."""
    from sqlalchemy import text
    from sqlalchemy.orm import sessionmaker
    from score_weights.guards import install_immutable_guard

    with engine.begin() as conn:
        conn.execute(
            text("update score_weight_version set status = 'approved', effective_at = null "
                 "where kind = 'health' and status = 'active'")
        )
    S = sessionmaker(bind=engine, expire_on_commit=False)
    sess = S()
    install_immutable_guard(sess)
    try:
        row = sess.query(ScoreWeightVersion).filter_by(kind="health").one()
        row.status = "active"
        row.effective_at = utcnow()
        row.weights = [40, 20, 15, 15, 10]
        with pytest.raises(ImmutableAfterApproval):
            sess.flush()
    finally:
        sess.close()


def test_approved_to_rejected_payload_smuggle_blocked_in_orm(seeded, session):
    """Guard checks the OLD status too: moving an approved row to a status
    outside the protected set must not smuggle a payload edit through."""
    v = get_active(session, ORG, "health")
    v.status = "approved"
    session.flush()  # status-only change: allowed (payload untouched)
    v.status = "rejected"
    v.weights = [25, 25, 25, 15, 10]
    with pytest.raises(ImmutableAfterApproval):
        session.flush()
    session.rollback()


def test_entering_approved_with_payload_change_blocked_in_orm(seeded, session):
    """The guard's other half: a row that was candidate/pending in the DB must
    not ride into `approved` with a payload edit in the SAME flush — otherwise
    the freeze could be dodged at the approval moment itself."""
    v = create_version(session, ORG, "health", list(HEALTH_V), HEALTH_T, submitted_by="u")
    submit(session, v)
    approve(session, v, "boss")  # status pending_approval -> approved, not flushed yet
    v.weights = [25, 25, 25, 15, 10]  # last-second tweak smuggled into the approval flush
    with pytest.raises(ImmutableAfterApproval):
        session.flush()
    session.rollback()


def test_approved_row_payload_update_blocked_in_database_even_not_active(seeded, engine):
    """Trigger scope covers approved AND retired rows, not just the active one."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    with engine.begin() as conn:
        conn.execute(
            text("update score_weight_version set status = 'approved', effective_at = null "
                 "where kind = 'health' and status = 'active'")
        )
        with pytest.raises(DBAPIError) as exc:
            conn.execute(
                text("update score_weight_version set weights = '[10,20,30,20,20]'::jsonb "
                     "where kind = 'health' and status = 'approved'")
            )
        assert "read-only once approved" in str(exc.value)


# ── validation ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad",
    [
        [30, 25, 20, 15, 9],          # does not sum to 100
        [40, 30, 20, 10],             # four entries THAT SUM TO 100 — only the length gate stops this
        [20, 20, 20, 15, 15, 10],     # six entries, also summing to 100
        [30, 25, 20, 15],             # four entries (also wrong sum)
        [30, 25, 20, 15, 10, 20],     # six entries (also wrong sum)
        [30, 25, 20, 15, 10.0],       # float sneaking in
        [True, 25, 25, 24, 25],      # bool is an int subclass — must be rejected (sums to 100, so only the type gate stops it)
        {"activity": 30, "engagement": 25, "response": 20, "transactions": 15, "tenure": 10},  # object, not array
    ],
)
def test_health_weights_matrix_rejected(session, clean_rows, bad):
    with pytest.raises(ValidationError) as exc:
        create_version(session, ORG, "health", bad, HEALTH_T, submitted_by="u")
    assert exc.value.field == "weights"


def test_match_weights_sum_and_types(session, clean_rows):
    with pytest.raises(ValidationError):
        create_version(session, ORG, "match", {"industry": 50, "region": 40}, MATCH_T, submitted_by="u")
    with pytest.raises(ValidationError):
        create_version(session, ORG, "match", {"industry": 50.5, "region": 49.5}, MATCH_T, submitted_by="u")
    ok = create_version(session, ORG, "match", {"industry": 60, "region": 40}, MATCH_T, submitted_by="u")
    assert ok.weights["industry"] == 60


def test_threshold_rules(session, clean_rows):
    with pytest.raises(ValidationError):
        create_version(session, ORG, "health", HEALTH_V, {"active_min": 30, "silent_max": 30, "silent_days": 90}, submitted_by="u")
    with pytest.raises(ValidationError):
        create_version(session, ORG, "health", HEALTH_V, {"active_min": 60, "silent_max": 30}, submitted_by="u")
    with pytest.raises(ValidationError):
        create_version(session, ORG, "match", MATCH_V, {}, submitted_by="u")


def test_active_row_without_effective_at_rejected_by_check(session, clean_rows):
    """CHECK ck_sww_active_needs_effective_at: raw insert as active with no
    effective_at must fail at the database."""
    import json

    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    with pytest.raises(DBAPIError):
        with session.begin_nested():
            session.execute(
                text(
                    "insert into score_weight_version "
                    "(org_id, kind, version_no, weights, thresholds, missing_policy, status, "
                    " submitted_by, created_by) "
                    "values (cast(:o as uuid), 'health', 77, cast(:w as jsonb), "
                    "cast(:t as jsonb), "
                    "'neutral', 'active', 'x', 'x')"
                ),
                {
                    "o": ORG,
                    "w": json.dumps([30, 25, 20, 15, 10]),
                    "t": json.dumps({"active_min": 60, "silent_max": 30, "silent_days": 90}),
                },
            )
    session.rollback()


# ── advisory-lock numbering under concurrency ────────────────────────────────


def test_numbering_waits_for_the_advisory_lock(test_url, clean_rows):
    """A second transaction must WAIT while the first holds the (org, kind)
    numbering lock.

    The earlier version of this test started two threads and only asserted the
    numbers they ended up with. Under the "lock dropped" mutation those threads
    often serialise by luck, get [1, 2] anyway, and the test passes — so the
    mutant lived whenever thread B happened to commit after thread A. Asserting
    the *block itself* is what makes the guarantee testable: with the lock the
    waiter cannot produce a number until the holder commits; without it, the
    waiter returns 1 immediately.
    """
    import threading

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from score_weights.service import _next_version_no

    engine = create_engine(test_url)
    S = sessionmaker(bind=engine, expire_on_commit=False)
    holder = S()
    waiter_numbers: list[int] = []
    entered = threading.Event()
    returned = threading.Event()

    def waiter():
        s = S()
        try:
            entered.set()
            waiter_numbers.append(_next_version_no(s, ORG, "health"))
            returned.set()
        finally:
            s.rollback()
            s.close()

    try:
        assert _next_version_no(holder, ORG, "health") == 1  # takes the xact lock
        t = threading.Thread(target=waiter)
        t.start()
        assert entered.wait(5), "waiter thread never started"
        # One second is far beyond the lock's own latency: if the waiter is not
        # blocked here, nothing is serialising the counter.
        assert not returned.wait(1.0), (
            "a second transaction got a version_no while the first still held the lock"
        )
        holder.add(
            ScoreWeightVersion(
                org_id=uuid.UUID(ORG),
                kind="health",
                version_no=1,
                weights=list(HEALTH_V),
                thresholds=dict(HEALTH_T),
                missing_policy="neutral",
                status="candidate",
                submitted_by="lock-holder",
                created_by="lock-holder",
            )
        )
        holder.flush()
        holder.commit()  # releases the transaction-scoped advisory lock
        assert returned.wait(30), "waiter never resumed after the lock was released"
        t.join(30)
        assert waiter_numbers == [2]  # adjacent, not a recycled 1
    finally:
        holder.rollback()
        holder.close()
        engine.dispose()


# ── production wiring: the factory the application actually uses ─────────────
#
# Every test above builds its own sessionmaker and calls install_immutable_guard()
# by hand. That is exactly why the missing production wiring went unnoticed: the
# suite proved the guard works, never that it is installed outside tests.


def test_production_session_factory_blocks_approval_smuggle(seeded, test_url, monkeypatch):
    """A row must not ride into `approved` carrying a payload edit in the same
    flush — asserted through db.session_factory(), not a hand-built session."""
    from score_weights import db as weights_db

    monkeypatch.setenv("SWE_PG_URL", test_url)
    weights_db.reset_engine()
    session = weights_db.session_factory()()
    try:
        v = create_version(session, ORG, "health", list(HEALTH_V), HEALTH_T, submitted_by="cal")
        submit(session, v)
        approve(session, v, "boss")          # pending_approval -> approved, not flushed yet
        v.weights = [25, 25, 25, 15, 10]     # last-second tweak smuggled into the approval flush
        with pytest.raises(ImmutableAfterApproval):
            session.flush()
    finally:
        session.rollback()
        session.close()
        weights_db.reset_engine()


def test_production_session_factory_still_allows_status_transitions(seeded, test_url, monkeypatch):
    """Control for the test above: installing the guard must not freeze the
    lifecycle. Retiring an active row stays legal through the same factory."""
    from score_weights import db as weights_db

    monkeypatch.setenv("SWE_PG_URL", test_url)
    weights_db.reset_engine()
    session = weights_db.session_factory()()
    try:
        v = get_active(session, ORG, "health")
        assert v is not None
        v.status = "retired"
        session.flush()  # no ImmutableAfterApproval
    finally:
        session.rollback()
        session.close()
        weights_db.reset_engine()

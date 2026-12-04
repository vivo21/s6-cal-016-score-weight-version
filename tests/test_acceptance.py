"""Acceptance criteria for S6-CAL-016.

AC1 同一 kind 插入第二条 active 失败（部分唯一索引，绕开服务层直接插）
AC2 导入 version 1 后 get_active_weights('health') 返回 30、25、20、15、10
AC3 发布切换消息后 1 秒内各进程读到新版本（两个独立缓存实例 + 真 Redis）
"""
from __future__ import annotations

import json
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from conftest import HEALTH_T, HEALTH_V, MATCH_T, MATCH_V, ORG, REDIS_URL


# ── AC1 ───────────────────────────────────────────────────────────────────────


def test_second_active_same_kind_is_rejected_by_index(seeded, engine):
    """Insert through Core SQL — the index, not the service layer, is the judge."""
    with engine.begin() as conn:
        with pytest.raises(IntegrityError) as exc:
            conn.execute(
                text(
                    "insert into score_weight_version "
                    "(org_id, kind, version_no, weights, thresholds, missing_policy, status, "
                    " effective_at, submitted_by, created_by, approved_by, approved_at) "
                    "values (cast(:org as uuid), 'health', 99, cast(:w as jsonb), "
                    "        cast(:t as jsonb), "
                    "        'neutral', 'active', now(), 'x','x','x',now())"
                ),
                {
                    "org": ORG,
                    "w": json.dumps([10, 20, 30, 20, 20]),
                    "t": json.dumps({"active_min": 1, "silent_max": 0, "silent_days": 1}),
                },
            )
        assert "uq_score_weight_version_one_active" in str(exc.value)


def test_other_kind_and_other_org_active_are_allowed(seeded, engine):
    """The index is per (org, kind): match already has an active row for ORG —
    health too — so the free slots are: other kind for a new org."""
    with engine.begin() as conn:
        # same org: health + match actives already exist (seeded); a second of
        # either fails (tested above); actives for OTHER_ORG succeed:
        for kind, w, t, mp in (("health", HEALTH_V, HEALTH_T, "neutral"), ("match", MATCH_V, MATCH_T, "exclude")):
            conn.execute(
                text(
                    "insert into score_weight_version "
                    "(org_id, kind, version_no, weights, thresholds, missing_policy, status, "
                    " effective_at, submitted_by, created_by, approved_by, approved_at) "
                    "values (cast(:org as uuid), :kind, 1, cast(:w as jsonb), cast(:t as jsonb), "
                    "        :mp, 'active', now(), 'x','x','x',now())"
                ),
                {"org": "00000000-0000-4000-8000-000000000002", "kind": kind,
                 "w": json.dumps(w), "t": json.dumps(t), "mp": mp},
            )


def test_soft_deleted_active_frees_the_slot(seeded, engine):
    """The partial index says WHERE deleted_at IS NULL — a soft-deleted active no
    longer blocks, and a replacement active can be inserted."""
    with engine.begin() as conn:
        conn.execute(
            text("update score_weight_version set deleted_at = now() "
                 "where kind = 'health' and status = 'active' and cast(org_id as text) = :org"),
            {"org": ORG},
        )
        conn.execute(
            text(
                "insert into score_weight_version "
                "(org_id, kind, version_no, weights, thresholds, missing_policy, status, "
                " effective_at, submitted_by, created_by, approved_by, approved_at) "
                "values (cast(:org as uuid), 'health', 98, cast(:w as jsonb), "
                "        cast(:t as jsonb), "
                "        'neutral', 'active', now(), 'x','x','x',now())"
            ),
            {
                "org": ORG,
                "w": json.dumps([10, 20, 30, 20, 20]),
                "t": json.dumps({"active_min": 1, "silent_max": 0, "silent_days": 1}),
            },
        )


# ── AC2 ───────────────────────────────────────────────────────────────────────


def _read_via_get_active(mig_url: str):
    """Point the package at the freshly-migrated DB and read through the API."""
    import os

    from score_weights import db as swe_db
    from score_weights.reader import get_active_weights, reset_process_cache

    os.environ["SWE_PG_URL"] = mig_url
    swe_db.reset_engine()
    reset_process_cache()
    try:
        health = get_active_weights("health")
        match = get_active_weights("match")
    finally:
        reset_process_cache()
        swe_db.reset_engine()
    return health, match


def test_imported_version_one_health_weights(mig_url):
    """`alembic upgrade head` on an EMPTY database imports the existing module
    weights as version 1 (active); get_active_weights('health') then returns
    30, 25, 20, 15, 10 — ordered array, not a reordered object."""
    from conftest import alembic_head

    alembic_head(mig_url)
    health, _ = _read_via_get_active(mig_url)
    assert health is not None
    assert health.weights == [30, 25, 20, 15, 10]
    assert health.version_no == 1
    assert health.kind == "health"
    assert health.thresholds == {"active_min": 60, "silent_max": 30, "silent_days": 90}
    assert health.missing_policy == "neutral"
    assert health.effective_at is not None


def test_imported_version_one_match_weights(mig_url):
    _, match = _read_via_get_active(mig_url)
    assert match is not None
    assert match.weights == MATCH_V
    assert match.thresholds == MATCH_T
    assert match.version_no == 1


# ── AC3 ───────────────────────────────────────────────────────────────────────


def test_switch_propagates_to_two_process_caches_within_one_second(seeded, test_url, redis_url):
    """Two independent caches (stand-ins for two OS processes), real Redis
    pub/sub. After activate+publish, both must see version 2 within 1.0 s."""
    import os

    from score_weights import db as swe_db
    from score_weights.reader import (
        INVALIDATE_CHANNEL,
        RedisBus,
        WeightCache,
        _load_from_db,
        reset_process_bus,
    )
    from score_weights.service import activate, approve, create_version, submit

    reset_process_bus()  # drop any LoopbackBus left by earlier tests
    swe_db.reset_engine()
    os.environ["SWE_PG_URL"] = test_url
    swe_db.reset_engine()

    bus_pub = RedisBus(redis_url)
    bus_sub_a, bus_sub_b = RedisBus(redis_url), RedisBus(redis_url)
    cache_a = WeightCache(_load_from_db, bus_sub_a)
    cache_b = WeightCache(_load_from_db, bus_sub_b)

    # prewarm both caches with v1
    assert cache_a.get(ORG, "health").version_no == 1
    assert cache_b.get(ORG, "health").version_no == 1

    # build v2 (30/30/15/15/10 — still sums to 100) and switch over
    engine = swe_db.get_engine()
    S = swe_db.session_factory()
    session = S()
    try:
        v2 = create_version(session, ORG, "health", [30, 30, 15, 15, 10], HEALTH_T, submitted_by="u1")
        submit(session, v2)
        approve(session, v2, "boss")
        activate(session, v2)
        session.commit()
        t0 = time.monotonic()

        seen_a = seen_b = None
        deadline = t0 + 1.0
        while time.monotonic() < deadline and not (seen_a and seen_b):
            if not seen_a and cache_a.get(ORG, "health").version_no == 2:
                seen_a = time.monotonic() - t0
            if not seen_b and cache_b.get(ORG, "health").version_no == 2:
                seen_b = time.monotonic() - t0
        assert seen_a is not None, "cache A never saw v2 within 1s"
        assert seen_b is not None, "cache B never saw v2 within 1s"
        print(f"AC3 latencies: A={seen_a*1000:.0f}ms B={seen_b*1000:.0f}ms")
        # and the new weights actually arrive
        assert cache_a.get(ORG, "health").weights == [30, 30, 15, 15, 10]
    finally:
        session.close()
        bus_pub.close()
        bus_sub_a.close()
        bus_sub_b.close()
    swe_db.reset_engine()


def test_without_publish_the_old_version_is_still_served(seeded, test_url, redis_url):
    """Negative control for AC3: same switch, no publish message. A 60s cache
    keeps serving v1 after 1s — proving the message, not a short TTL, invalidates."""
    import os

    from score_weights import db as swe_db
    from score_weights.reader import RedisBus, WeightCache, _load_from_db
    from score_weights.service import activate, approve, create_version, submit

    swe_db.reset_engine()
    os.environ["SWE_PG_URL"] = test_url
    swe_db.reset_engine()

    bus = RedisBus(redis_url)
    cache = WeightCache(_load_from_db, bus, ttl=60.0)
    assert cache.get(ORG, "health").version_no == 1

    session = swe_db.session_factory()()
    try:
        v2 = create_version(session, ORG, "health", [30, 30, 15, 15, 10], HEALTH_T, submitted_by="u1")
        submit(session, v2)
        approve(session, v2, "boss")
        activate(session, v2, publish=False)
        session.commit()
        time.sleep(1.0)
        assert cache.get(ORG, "health").version_no == 1  # stale until TTL or a message
    finally:
        session.close()
        bus.close()
    swe_db.reset_engine()

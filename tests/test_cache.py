"""Cache behaviour: 60s TTL, per-(org,kind) keys, loopback bus equivalence,
and the two-process proof script runs end-to-end against real Redis."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from conftest import HEALTH_T, HEALTH_V, MATCH_T, MATCH_V, ORG, OTHER_ORG, ROOT, REDIS_URL
from score_weights.reader import (
    ActiveWeights,
    INVALIDATE_CHANNEL,
    LoopbackBus,
    RedisBus,
    WeightCache,
)


def _row(kind="health", vno=1, weights=None):
    return ActiveWeights(
        kind=kind,
        version_no=vno,
        weights=weights or list(HEALTH_V),
        thresholds=dict(HEALTH_T),
        missing_policy="neutral",
        effective_at="2026-12-04T00:00:00+00:00",
        rollback_of=None,
    )


class CountingLoader:
    def __init__(self, value):
        self.value = value
        self.calls = 0

    def __call__(self, org, kind):
        self.calls += 1
        return self.value


def test_cache_hits_avoid_reload_and_expires_after_ttl():
    clock = {"t": 1000.0}
    loader = CountingLoader(_row())
    cache = WeightCache(loader, LoopbackBus(), clock=lambda: clock["t"], ttl=60.0)
    cache.get(ORG, "health")
    cache.get(ORG, "health")
    assert loader.calls == 1
    clock["t"] += 59.0
    cache.get(ORG, "health")
    assert loader.calls == 1
    clock["t"] += 2.0
    cache.get(ORG, "health")
    assert loader.calls == 2  # past 60s -> reloaded


def test_cache_keys_are_per_org_and_kind():
    seen = []

    def loader(org, kind):
        seen.append((org, kind))
        return _row(kind=kind)

    cache = WeightCache(loader, LoopbackBus())
    cache.get(ORG, "health")
    cache.get(OTHER_ORG, "health")
    cache.get(ORG, "match")
    assert seen == [(ORG, "health"), (OTHER_ORG, "health"), (ORG, "match")]


def test_invalidate_message_evicts_only_the_named_key():
    loader = CountingLoader(_row())
    bus = LoopbackBus()
    cache = WeightCache(loader, bus)
    cache.get(ORG, "health")
    cache.get(ORG, "match")
    bus.publish(INVALIDATE_CHANNEL, {"org_id": ORG, "kind": "health", "version_no": 2})
    cache.get(ORG, "health")
    cache.get(ORG, "match")
    assert loader.calls == 3  # health reloaded, match still cached


def test_loopback_bus_uses_json_like_redis():
    """Same payload path both buses: a non-serialisable payload must blow up
    identically (tests catch transport-shape bugs early)."""
    bus = LoopbackBus()
    got = []
    bus.subscribe(INVALIDATE_CHANNEL, got.append)
    bus.publish(INVALIDATE_CHANNEL, {"org_id": ORG, "kind": "health", "version_no": 2})
    assert got and got[0]["version_no"] == 2
    with pytest.raises(TypeError):
        bus.publish(INVALIDATE_CHANNEL, {"bad": {1, 2, 3}})  # set is not JSON


def test_real_redis_roundtrip(redis_url):
    import time

    bus_pub = RedisBus(redis_url)
    bus_sub = RedisBus(redis_url)
    received: list[dict] = []
    bus_sub.subscribe(INVALIDATE_CHANNEL, received.append)
    time.sleep(0.3)  # give the subscription handshake a moment
    payload = {"org_id": ORG, "kind": "health", "version_no": 42, "published_at": time.time()}
    bus_pub.publish(INVALIDATE_CHANNEL, payload)
    deadline = time.monotonic() + 2.0
    while not received and time.monotonic() < deadline:
        time.sleep(0.02)
    bus_pub.close()
    bus_sub.close()
    assert received and received[0]["version_no"] == 42


def test_two_process_proof_script_runs(test_url, redis_url):
    """scripts/prove_two_processes.py: two real OS processes, one publishes, the
    other reports the version it reads and when. AC3 evidence, reproducible."""
    env = {"SWE_PG_URL": test_url, "REDIS_URL": redis_url, "ORG": ORG}
    import os

    full_env = dict(os.environ)
    full_env.update(env)
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "prove_two_processes.py")],
        capture_output=True, text=True, timeout=90, env=full_env,
    )
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert "child_saw_version=2" in out
    assert "child_switch_seconds=" in out

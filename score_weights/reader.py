"""get_active_weights + per-process 60s cache + Redis switch broadcast.

The ticket's AC3: after a version switch is published, every process must see
the new weights within one second. The cache TTL (60s) is only the fallback —
the pub/sub message is what makes the switch immediate.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable

INVALIDATE_CHANNEL = "score_weight_version.invalidate"
CACHE_TTL_SECONDS = 60.0

# Seed migration registers version 1 for this org (documented in README);
# get_active_weights falls back to it when the caller has no tenant context.
DEFAULT_ORG_ID = os.environ.get("SWE_DEFAULT_ORG_ID", "00000000-0000-4000-8000-000000000001")


@dataclass(frozen=True)
class ActiveWeights:
    kind: str
    version_no: int
    weights: list | dict
    thresholds: dict
    missing_policy: str
    effective_at: str | None
    rollback_of: str | None

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "version_no": self.version_no,
            "weights": self.weights,
            "thresholds": self.thresholds,
            "missing_policy": self.missing_policy,
            "effective_at": self.effective_at,
            "rollback_of": self.rollback_of,
        }


class PublishBus:
    """Minimal pub/sub seam: real Redis, or the loopback bus for tests.

    Messages must be JSON-serialisable dicts on both ends so the loopback bus
    keeps the same serialisation path as Redis (catches serialization bugs).
    """

    def publish(self, channel: str, payload: dict) -> None: ...
    def subscribe(self, channel: str, on_message: Callable[[dict], None]) -> None: ...


class LoopbackBus:
    """Same-process bus used when no broker is configured; shares the JSON
    (de)serialisation path with Redis so behaviour matches."""

    def __init__(self) -> None:
        self._subs: list[Callable[[dict], None]] = []

    def publish(self, channel: str, payload: dict) -> None:
        data = json.dumps(payload)
        for cb in list(self._subs):
            cb(json.loads(data))

    def subscribe(self, channel: str, on_message: Callable[[dict], None]) -> None:
        self._subs.append(on_message)


class RedisBus:
    """Redis pub/sub. URL from REDIS_URL only (platform rule: env vars)."""

    def __init__(self, url: str | None = None) -> None:
        import redis

        self._url = url or os.environ["REDIS_URL"]
        self._redis = redis.Redis.from_url(self._url)
        self._listeners: list[tuple[object, threading.Thread]] = []

    def publish(self, channel: str, payload: dict) -> None:
        self._redis.publish(channel, json.dumps(payload))

    def subscribe(self, channel: str, on_message: Callable[[dict], None]) -> None:
        pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
        pubsub.subscribe(**{channel: lambda msg: on_message(json.loads(msg["data"]))})
        thread = pubsub.run_in_thread(sleep_time=0.05, daemon=True)
        self._listeners.append((pubsub, thread))

    def close(self) -> None:
        for pubsub, thread in self._listeners:
            thread.stop()
            pubsub.close()
        self._listeners.clear()


class WeightCache:
    """Per-process cache keyed by (org_id, kind), 60s TTL, invalidation-aware."""

    def __init__(self, load_fn: Callable[[str, str], ActiveWeights | None], bus: PublishBus,
                 clock: Callable[[], float] = time.monotonic, ttl: float = CACHE_TTL_SECONDS) -> None:
        self._load = load_fn
        self._clock = clock
        self._ttl = ttl
        self._data: dict[tuple[str, str], tuple[ActiveWeights | None, float]] = {}
        self._lock = threading.Lock()
        self._bus = bus
        bus.subscribe(INVALIDATE_CHANNEL, self._on_invalidate)

    def _on_invalidate(self, payload: dict) -> None:
        key = (str(payload.get("org_id")), str(payload.get("kind")))
        with self._lock:
            self._data.pop(key, None)

    def get(self, org_id: str, kind: str) -> ActiveWeights | None:
        key = (str(org_id), str(kind))
        now = self._clock()
        with self._lock:
            hit = self._data.get(key)
            if hit is not None and now - hit[1] < self._ttl:
                return hit[0]
        value = self._load(org_id, kind)
        with self._lock:
            self._data[key] = (value, self._clock())
        return value

    def invalidate(self, org_id: str, kind: str) -> None:
        with self._lock:
            self._data.pop((str(org_id), str(kind)), None)


def make_default_bus() -> PublishBus:
    url = os.environ.get("REDIS_URL")
    if url:
        return RedisBus(url)
    return LoopbackBus()


_DEFAULT_BUS: PublishBus | None = None
_BUS_LOCK = threading.Lock()


def process_bus() -> PublishBus:
    """One shared bus per process (publishers reuse it; subscribers are per-cache)."""
    global _DEFAULT_BUS
    with _BUS_LOCK:
        if _DEFAULT_BUS is None:
            _DEFAULT_BUS = make_default_bus()
        return _DEFAULT_BUS


def reset_process_bus() -> None:
    global _DEFAULT_BUS
    with _BUS_LOCK:
        if isinstance(_DEFAULT_BUS, RedisBus):
            _DEFAULT_BUS.close()
        _DEFAULT_BUS = None


# process-wide singleton, wired lazily so importing the module never needs a DB
_CACHE: WeightCache | None = None
_CACHE_LOCK = threading.Lock()


def _load_from_db(org_id: str, kind: str) -> ActiveWeights | None:
    from .db import session_factory
    from .models import ScoreWeightVersion
    from sqlalchemy import select

    with session_factory()() as session:
        row = session.execute(
            select(ScoreWeightVersion).where(
                ScoreWeightVersion.org_id == uuid.UUID(str(org_id)),
                ScoreWeightVersion.kind == kind,
                ScoreWeightVersion.status == "active",
                ScoreWeightVersion.deleted_at.is_(None),
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return ActiveWeights(
            kind=row.kind,
            version_no=row.version_no,
            weights=row.weights,
            thresholds=row.thresholds,
            missing_policy=row.missing_policy,
            effective_at=row.effective_at.isoformat() if row.effective_at else None,
            rollback_of=str(row.rollback_of) if row.rollback_of else None,
        )


def get_cache() -> WeightCache:
    global _CACHE
    with _CACHE_LOCK:
        if _CACHE is None:
            _CACHE = WeightCache(_load_from_db, make_default_bus())
        return _CACHE


def reset_process_cache() -> None:
    """Tests swap databases underneath the process; drop the singleton."""
    global _CACHE
    with _CACHE_LOCK:
        _CACHE = None


def get_active_weights(kind: str, org_id: str | None = None) -> ActiveWeights | None:
    """The read seam both scoring modules attach to.

    None only when nothing is active for that (org, kind) — callers decide their
    degraded-mode behaviour; the version row itself carries missing_policy for
    per-feature misses, which is a different question.
    """
    org = org_id or os.environ.get("SWE_DEFAULT_ORG_ID") or DEFAULT_ORG_ID
    return get_cache().get(org, kind)


def publish_switch(org_id: str, kind: str, version_no: int, bus: PublishBus | None = None) -> None:
    """Called by the service right after an activate/rollback commits."""
    bus = bus or process_bus()
    bus.publish(
        INVALIDATE_CHANNEL,
        {
            "org_id": str(org_id),
            "kind": str(kind),
            "version_no": int(version_no),
            "published_at": time.time(),
        },
    )

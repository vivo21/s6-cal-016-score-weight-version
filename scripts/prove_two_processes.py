"""AC3 proof across two real OS processes (ticket: 各进程读到新版本 1 秒内).

Parent: seeds one active v1, spawns the child, waits until the child confirms
its cache is warmed with v1, then builds v2, activates + commits + publishes.
Child: subscribes first, warms its cache (must be v1 — handshake tells the
parent it may proceed), then polls ONLY the cache: the sole path to v2 within
the 60s TTL is the Redis message.

Run:  python scripts/prove_two_processes.py   (env: SWE_PG_URL, REDIS_URL)
Output lines (asserted by the test suite):
  child_warmed_version=1
  parent_published_version=2 at=<ts>
  child_saw_version=2
  child_switch_seconds=<float since publish>
  AC3-OK parent_direct_read_version=2
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ORG = os.environ.get("ORG", "00000000-0000-4000-8000-000000000001")
HEALTH_T = {"active_min": 60, "silent_max": 30, "silent_days": 90}
V1 = [30, 25, 20, 15, 10]
V2 = [30, 30, 15, 15, 10]

def _run_dir() -> Path:
    """Per-run handshake directory.

    A fixed path in the repo had to be deleted at the start and end of every run.
    On a host with extended-delete protection, that repeated `unlink` is exactly
    what trips SAFE_DELETE_BULK_CONFIRM_REQUIRED once enough runs accumulate in a
    session — the proof then fails for a reason that has nothing to do with the
    code under test. A fresh temp dir per run needs no deletion at all and keeps
    the working tree clean.
    """
    d = os.environ.get("PROOF_DIR")
    if d:
        return Path(d)
    created = Path(tempfile.mkdtemp(prefix="p2216-proof-"))
    os.environ["PROOF_DIR"] = str(created)  # inherited by the child process
    return created


WARMED: Path
PUBLISHED: Path


def _wipe_and_seed_v1() -> None:
    from sqlalchemy import text

    from score_weights.db import session_factory

    with session_factory()() as s:
        s.execute(text("truncate table score_weight_version restart identity"))
        s.execute(
            text(
                "insert into score_weight_version "
                "(org_id, kind, version_no, weights, thresholds, missing_policy, status, "
                " effective_at, submitted_by, created_by, approved_by, approved_at) "
                "values (cast(:o as uuid), 'health', 1, cast(:w as jsonb), cast(:t as jsonb), "
                " 'neutral', 'active', now(), 'proof', 'proof', 'proof', now())"
            ),
            {"o": ORG, "w": json.dumps(V1), "t": json.dumps(HEALTH_T)},
        )
        s.commit()


def _write_handshake(path: Path, payload: str) -> None:
    """Publish a handshake file atomically.

    `write_text` creates the file first and writes the bytes after, so a poller
    that reacts to `.exists()` can read '' in that window — on Windows this made
    the proof fail roughly once in twenty runs with
    `ValueError: could not convert string to float: ''`.
    """
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)  # atomic on NTFS and POSIX: absent, or complete


def role_child() -> int:
    from score_weights.reader import WeightCache, _load_from_db, make_default_bus

    cache = WeightCache(_load_from_db, make_default_bus())
    first = cache.get(ORG, "health")
    print(f"child_warmed_version={first.version_no}", flush=True)
    if first.version_no != 1:
        print("child_aborted: expected to warm on v1 before any switch", flush=True)
        return 2
    _write_handshake(WARMED, str(first.version_no))

    # Poll ONLY the cache from here: with a 60s TTL, the cache can only learn
    # about v2 through the Redis invalidation message.
    published_at: float | None = None
    give_up = time.monotonic() + 30.0
    while published_at is None:
        try:
            published_at = float(PUBLISHED.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            # absent, or seen between create and write: keep waiting
            if time.monotonic() > give_up:
                print("child_aborted: publish handshake never arrived", flush=True)
                return 2
            time.sleep(0.01)
    deadline = published_at + 1.0
    while time.time() < deadline:
        aw = cache.get(ORG, "health")
        if aw.version_no == 2:
            dt = time.time() - published_at
            if aw.weights != V2:
                print(f"child_wrong_payload: {aw.weights}", flush=True)
                return 3
            print("child_saw_version=2", flush=True)
            print(f"child_switch_seconds={dt:.3f}", flush=True)
            return 0
        time.sleep(0.005)
    print("child_timeout: cache still served v1 one second after publish", flush=True)
    return 1


def role_parent() -> int:
    from sqlalchemy import select

    from score_weights.db import session_factory
    from score_weights.models import ScoreWeightVersion
    from score_weights.reader import publish_switch
    from score_weights.service import activate, approve, create_version, submit

    _wipe_and_seed_v1()

    child = subprocess.Popen(
        [sys.executable, str(Path(__file__)), "child"], env=os.environ.copy()
    )
    try:
        # handshake: the child must report its cache warmed on v1 — otherwise it
        # started after the switch and the proof would be worthless.
        deadline = time.monotonic() + 20.0
        while not WARMED.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not WARMED.exists():
            print("parent_aborted: child never confirmed warm", flush=True)
            return 2

        session = session_factory()()
        v2 = create_version(session, ORG, "health", V2, HEALTH_T, submitted_by="proof")
        submit(session, v2)
        approve(session, v2, "proof-boss")
        activate(session, v2, publish=False)
        session.commit()
        session.close()

        t0 = time.time()
        publish_switch(ORG, "health", 2)
        _write_handshake(PUBLISHED, str(t0))
        print(f"parent_published_version=2 at={t0:.3f}", flush=True)

        rc = child.wait(timeout=30)
        if rc == 0:
            s = session_factory()()
            row = s.execute(
                select(ScoreWeightVersion).where(
                    ScoreWeightVersion.kind == "health",
                    ScoreWeightVersion.status == "active",
                )
            ).scalar_one()
            assert row.version_no == 2 and row.weights == V2
            s.close()
            print("AC3-OK parent_direct_read_version=2", flush=True)
        return rc
    finally:
        if child.poll() is None:
            child.kill()


def main() -> int:
    global WARMED, PUBLISHED
    run_dir = _run_dir()
    WARMED = run_dir / "warmed"
    PUBLISHED = run_dir / "published"
    role = sys.argv[1] if len(sys.argv) > 1 else "parent"
    return role_child() if role == "child" else role_parent()


if __name__ == "__main__":
    sys.exit(main())

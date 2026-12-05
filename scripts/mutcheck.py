"""Mutation check (SOP 4.4): re-inject known defects, the suite MUST fail.

Each mutation edits one source spot, runs the full test suite, and requires a
non-zero exit. A mutation that still passes means the tests do not guard that
behaviour. Run:  python scripts/mutcheck.py
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MUTATIONS = [
    # -- AC1: the one-active partial unique index -----------------------------
    (
        "schema: one-active index loses its partial WHERE clause",
        "alembic/versions/a1sww001schema.py",
        "        unique=True,\n"
        "        postgresql_where=sa.text(\"status = 'active' AND deleted_at IS NULL\"),\n"
        "    )",
        "        unique=True,\n"
        "    )",
    ),
    (
        "schema: one-active index not created at all",
        "alembic/versions/a1sww001schema.py",
        "    op.create_index(\n"
        "        \"uq_score_weight_version_one_active\",\n"
        "        \"score_weight_version\",\n"
        "        [\"org_id\", \"kind\"],\n"
        "        unique=True,\n"
        "        postgresql_where=sa.text(\"status = 'active' AND deleted_at IS NULL\"),\n"
        "    )",
        "    pass  # index deleted in this mutant",
    ),

    # -- immutability: DB trigger ----------------------------------------------
    (
        "trigger: payload comparison only watches weights",
        "alembic/versions/a2sww002trigger.py",
        "(NEW.weights IS DISTINCT FROM OLD.weights OR NEW.thresholds IS DISTINCT FROM OLD.thresholds)",
        "(NEW.weights IS DISTINCT FROM OLD.weights)",
    ),
    (
        "trigger: payload comparison only watches thresholds",
        "alembic/versions/a2sww002trigger.py",
        "(NEW.weights IS DISTINCT FROM OLD.weights OR NEW.thresholds IS DISTINCT FROM OLD.thresholds)",
        "(NEW.thresholds IS DISTINCT FROM OLD.thresholds)",
    ),
    (
        "trigger: protection scope narrowed to status='active' only",
        "alembic/versions/a2sww002trigger.py",
        "OLD.status IN ('approved','active','retired')",
        "OLD.status = 'active'",
    ),

    # -- immutability: ORM guard ------------------------------------------------
    (
        "guard: only the new status is checked (leaving smuggeled)",
        "score_weights/guards.py",
        "            if was_status not in IMMUTABLE_STATUSES and new_status not in IMMUTABLE_STATUSES:\n"
        "                continue",
        "            if new_status not in IMMUTABLE_STATUSES:\n"
        "                continue",
    ),
    (
        "guard: only the old status is checked (entering smuggeled)",
        "score_weights/guards.py",
        "            if was_status not in IMMUTABLE_STATUSES and new_status not in IMMUTABLE_STATUSES:\n"
        "                continue",
        "            if was_status not in IMMUTABLE_STATUSES:\n"
        "                continue",
    ),
    (
        "guard: thresholds dropped from the protected fields",
        "score_weights/guards.py",
        'IMMUTABLE_FIELDS = ("weights", "thresholds")',
        'IMMUTABLE_FIELDS = ("weights",)',
    ),
    (
        "wiring: guard not installed in the production session factory",
        "score_weights/db.py",
        "        install_immutable_guard(_SessionLocal)\n",
        "",
    ),

    # -- validation gates ---------------------------------------------------------
    (
        "validate: float sneaks through (isinstance int instead of type is int)",
        "score_weights/guards.py",
        "            if type(v) is not int or v < 0:\n"
        "                raise ValidationError(\"weights\", f\"entry {i} must be a non-negative integer, got {v!r}\")",
        "            if not isinstance(v, int) or v < 0:\n"
        "                raise ValidationError(\"weights\", f\"entry {i} must be a non-negative integer, got {v!r}\")",
    ),
    (
        "validate: health weight sum check removed",
        "score_weights/guards.py",
        "        if sum(weights) != 100:\n"
        "            raise ValidationError(\"weights\", f\"health weights must sum to 100, got {sum(weights)}\")",
        "        pass",
    ),
    (
        "validate: health array length check removed (dict passes via keys)",
        "score_weights/guards.py",
        "        if len(weights) != 5:\n"
        "            raise ValidationError(\"weights\", f\"health weights need exactly 5 entries, got {len(weights)}\")",
        "        pass",
    ),
    (
        "validate: active_min above silent_max rule removed",
        "score_weights/guards.py",
        "        if thresholds[\"active_min\"] <= thresholds[\"silent_max\"]:\n"
        "            raise ValidationError(\n"
        "                \"thresholds\", \"active_min must be above silent_max or no score could be both\"\n"
        "            )",
        "        pass",
    ),

    # -- version numbering ----------------------------------------------------------
    (
        "numbering: advisory lock dropped (race -> duplicate version_no)",
        "score_weights/service.py",
        "    session.execute(\n"
        "        text(\"select pg_advisory_xact_lock(hashtextextended(:k, 0))\"),\n"
        "        {\"k\": f\"sww:{org_id}:{kind}\"},\n"
        "    )\n",
        "",
    ),

    # -- activation switch ------------------------------------------------------------
    (
        "activate: retire-before-activate flush removed (index error mid-switch)",
        "score_weights/service.py",
        "        current.status = \"retired\"\n"
        "        # Flush the retire UPDATE before the activate UPDATE. The mapper's\n"
        "        # intra-flush write order is NOT guaranteed (the sibling rollback\n"
        "        # mutant shows one ordering; removing this flush in activate() flips\n"
        "        # it and hits the unique index): make retire-before-activate a\n"
        "        # contract, not an accident. Same transaction still: outside sessions\n"
        "        # see old-row or new-row, never both, never none.\n"
        "        session.flush()",
        "        current.status = \"retired\"",
    ),
    # NOTE (honest record): the equivalent mutation removing the explicit flush
    # in rollback_to() SURVIVES — the observed mapper order there happens to be
    # UPDATE-before-INSERT, so behaviour is unchanged. A surviving equivalent
    # mutant means no observable defect to guard; see README "证据".
    (
        "rollback: point-forward becomes status rewind (history rewritten)",
        "score_weights/service.py",
        "    new = ScoreWeightVersion(\n"
        "        org_id=uuid.UUID(str(org_id)),\n"
        "        kind=kind,\n"
        "        version_no=_next_version_no(session, org_id, kind),",
        "    new = target\n"
        "    new.status = \"active\"\n"
        "    _ = ScoreWeightVersion(\n"
        "        org_id=uuid.UUID(str(org_id)),\n"
        "        kind=kind,\n"
        "        version_no=999,",
    ),

    # -- AC3: cache + invalidation bus -------------------------------------------------
    (
        "cache: invalidation message ignored (TTL would be the only path)",
        "score_weights/reader.py",
        "        bus.subscribe(INVALIDATE_CHANNEL, self._on_invalidate)",
        "        pass  # bus.subscribe(INVALIDATE_CHANNEL, self._on_invalidate)",
    ),
    (
        "cache: invalidate evicts every key instead of the named one",
        "score_weights/reader.py",
        "        key = (str(payload.get(\"org_id\")), str(payload.get(\"kind\")))\n"
        "        with self._lock:\n"
        "            self._data.pop(key, None)",
        "        with self._lock:\n"
        "            self._data.clear()",
    ),
    (
        "cache: TTL gate inverted (always fresh -> switch never visible)",
        "score_weights/reader.py",
        "            if hit is not None and now - hit[1] < self._ttl:",
        "            if hit is not None:",
    ),
    (
        "publish: service stops broadcasting the switch",
        "score_weights/service.py",
        "        def _pub(session_):\n"
        "            publish_switch(str(row.org_id), row.kind, row.version_no)",
        "        def _pub(session_):\n"
        "            pass",
    ),
]


def run_suite() -> int:
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--no-header", "-x", "--tb=no"],
        cwd=ROOT, capture_output=True, text=True, timeout=600,
    )
    return r.returncode


def main() -> int:
    baseline = run_suite()
    print(f"baseline suite exit={baseline} (must be 0)")
    if baseline != 0:
        print("baseline must be green before mutation checking")
        return 1

    killed = 0
    skipped = 0
    for name, relpath, old, new in MUTATIONS:
        path = ROOT / relpath
        # Match against LF-normalised text (anchors are written with \n), but
        # write bytes so the file comes back exactly as it was — write_text()
        # would rewrite a CRLF file's line endings as a side effect.
        original = path.read_bytes()
        source = original.decode("utf-8").replace("\r\n", "\n")
        if old not in source:
            print(f"[SKIP-PATTERN] {name}: anchor not found — mutation out of date")
            skipped += 1
            continue
        path.write_bytes(source.replace(old, new, 1).encode("utf-8"))
        try:
            rc = run_suite()
        finally:
            path.write_bytes(original)
        status = "KILLED" if rc != 0 else "SURVIVED (BAD)"
        print(f"[{status}] {name}")
        if rc != 0:
            killed += 1
    total = len(MUTATIONS)
    print(f"mutcheck: {killed}/{total} mutants killed")
    if skipped:
        # A stale anchor means the mutation was never applied — reporting a kill
        # count without it would overstate the evidence.
        print(f"mutcheck: {skipped} anchor(s) not found — update MUTATIONS before trusting this run")
        return 1
    return 0 if killed == total else 1


if __name__ == "__main__":
    sys.exit(main())

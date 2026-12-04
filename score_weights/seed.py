"""Seed document loader — the version-1 weights live in seed_weights.json.

The seed migration calls load_seed(): edit the JSON before running the seed
migration to adjust what version 1 contains. If the file is absent (installed
wheel without package data), the embedded fallback matches the shipped file.
"""
from __future__ import annotations

import json
from pathlib import Path

_PATH = Path(__file__).with_name("seed_weights.json")

# Matches the shipped seed_weights.json; the ticket names the health row.
_FALLBACK = {
    "default_org_id": "00000000-0000-4000-8000-000000000001",
    "versions": [
        {
            "kind": "health",
            "weights": [30, 25, 20, 15, 10],
            "thresholds": {"active_min": 60, "silent_max": 30, "silent_days": 90},
            "missing_policy": "neutral",
        },
        {
            "kind": "match",
            "weights": {"industry": 30, "region": 20, "scale": 15, "demand_text": 20, "history": 15},
            "thresholds": {"min_display_score": 40},
            "missing_policy": "exclude",
        },
    ],
}


def load_seed() -> dict:
    if _PATH.exists():
        doc = json.loads(_PATH.read_text(encoding="utf-8"))
        # validate before the migration inserts anything
        from .guards import validate_thresholds, validate_weights

        for v in doc["versions"]:
            validate_weights(v["kind"], v["weights"])
            validate_thresholds(v["kind"], v["thresholds"])
        return doc
    return _FALLBACK

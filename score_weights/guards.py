"""Validation and the approved-after-immutability rule.

The immutability rule ("approved 之后 weights 与 thresholds 只读") is enforced
twice on purpose:
  * the ORM session guard here — good error messages for application code;
  * a PostgreSQL trigger (alembic migration) — so even psql cannot change them.
Status transitions stay allowed: they only touch status/effective_at/approver.
"""
from __future__ import annotations

from typing import Any

IMMUTABLE_FIELDS = ("weights", "thresholds")
IMMUTABLE_STATUSES = ("approved", "active", "retired")

# health weights are positional: README documents this order.
HEALTH_COMPONENT_ORDER = (
    "activity",      # 活跃行为
    "engagement",    # 互动参与
    "response",      # 响应速度
    "transactions",  # 交易往来
    "tenure",        # 会员年限
)


class ValidationError(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


class ImmutableAfterApproval(RuntimeError):
    def __init__(self, fields: tuple[str, ...]) -> None:
        super().__init__(
            f"weights and thresholds are read-only once approved (changed: {', '.join(fields)})"
        )
        self.fields = fields


def validate_weights(kind: str, weights: Any) -> None:
    if kind == "health":
        if not isinstance(weights, list):
            # dict form would lose ordering under jsonb key sorting — reject it.
            raise ValidationError(
                "weights",
                "health weights must be an ordered array of 5 integers "
                f"({', '.join(HEALTH_COMPONENT_ORDER)}), got {type(weights).__name__}",
            )
        if len(weights) != 5:
            raise ValidationError("weights", f"health weights need exactly 5 entries, got {len(weights)}")
        for i, v in enumerate(weights):
            # bool is an int subclass — type(v) is int rejects True/False.
            if type(v) is not int or v < 0:
                raise ValidationError("weights", f"entry {i} must be a non-negative integer, got {v!r}")
        if sum(weights) != 100:
            raise ValidationError("weights", f"health weights must sum to 100, got {sum(weights)}")
    elif kind == "match":
        if not isinstance(weights, dict) or not weights:
            raise ValidationError("weights", "match weights must be a non-empty object")
        total = 0
        for k, v in weights.items():
            if not isinstance(k, str) or not k:
                raise ValidationError("weights", "match weight keys must be non-empty strings")
            if type(v) is not int or v < 0:
                raise ValidationError("weights", f"match weight {k!r} must be a non-negative integer, got {v!r}")
            total += v
        if total != 100:
            raise ValidationError("weights", f"match weights must sum to 100, got {total}")
    else:
        raise ValidationError("kind", f"unknown kind {kind!r}")


def validate_thresholds(kind: str, thresholds: Any) -> None:
    if not isinstance(thresholds, dict):
        raise ValidationError("thresholds", "must be an object")
    if kind == "health":
        for key in ("active_min", "silent_max", "silent_days"):
            v = thresholds.get(key)
            if type(v) is not int or v < 0:
                raise ValidationError("thresholds", f"health threshold {key} must be a non-negative integer")
        if thresholds["active_min"] <= thresholds["silent_max"]:
            raise ValidationError(
                "thresholds", "active_min must be above silent_max or no score could be both"
            )
        if thresholds["silent_days"] <= 0:
            raise ValidationError("thresholds", "silent_days must be positive")
    elif kind == "match":
        v = thresholds.get("min_display_score")
        if type(v) is not int or v < 0:
            raise ValidationError("thresholds", "match threshold min_display_score must be a non-negative integer")


# ── ORM-level guard ───────────────────────────────────────────────────────────


def install_immutable_guard(session) -> None:
    """Attach the before_flush check to a Session (or sessionmaker class).

    Rule: a row whose status is — or is becoming — approved/active/retired may
    not have weights or thresholds changed in the same session flush. The DB
    trigger repeats the check for out-of-band writers (psql, other services).
    """
    from sqlalchemy import event

    @event.listens_for(session, "before_flush")
    def _check(session_, flush_context, instances):
        from sqlalchemy import inspect as sa_inspect

        bad: set[str] = set()
        for obj in session_.dirty:
            state = sa_inspect(obj)
            hist = state.get_history("status", None)
            was_status = hist.deleted[0] if hist.deleted else obj.status
            new_status = obj.status
            if was_status not in IMMUTABLE_STATUSES and new_status not in IMMUTABLE_STATUSES:
                continue
            for field in IMMUTABLE_FIELDS:
                if state.get_history(field, None).has_changes():
                    bad.add(field)
        if bad:
            raise ImmutableAfterApproval(tuple(sorted(bad)))

"""Read seam for the health-score and match modules (ticket: 之后两个模块只从本表读取).

The two modules must not import this package's session machinery; they depend on
these ports and receive ActiveWeights. Adapters for the real modules attach here
(README documents the integration points).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .reader import ActiveWeights, get_active_weights


class WeightsSource(Protocol):
    def active(self, kind: str) -> ActiveWeights | None: ...


class RegistryWeightsSource:
    """Production adapter: reads through get_active_weights (cached)."""

    def __init__(self, org_id: str | None = None) -> None:
        self._org_id = org_id

    def active(self, kind: str) -> ActiveWeights | None:
        return get_active_weights(kind, self._org_id)


@dataclass
class FixedWeightsSource:
    """Test/dev fake: a constant table of weights, no DB."""

    table: dict[str, ActiveWeights]

    def active(self, kind: str) -> ActiveWeights | None:
        return self.table.get(kind)

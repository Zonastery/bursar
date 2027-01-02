"""Bounded, host-invoked maintenance."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from bursar.shared.numbers import NonNegativeSafeInteger


class MaintenanceCounts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    expired_leases: NonNegativeSafeInteger = 0
    expired_credits: NonNegativeSafeInteger = 0
    plan_changes: NonNegativeSafeInteger = 0
    grace_periods: NonNegativeSafeInteger = 0
    rows_purged: NonNegativeSafeInteger = 0
    partitions_created: NonNegativeSafeInteger = 0
    partitions_dropped: NonNegativeSafeInteger = 0


class MaintenanceError(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str | None
    step: str
    code: str


class MaintenanceResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["completed", "partial", "busy"]
    has_more: StrictBool = False
    counts: MaintenanceCounts = Field(default_factory=MaintenanceCounts)
    errors: tuple[MaintenanceError, ...] = ()


QueryFn = Callable[[str, Sequence[Any] | None], list[dict[str, Any]]]


class BursarMaintenance:
    """Host-invoked tenant or operator maintenance."""

    def __init__(self, query: QueryFn, *, operator: bool = False) -> None:
        self._query = query
        self._operator = operator

    def run_once(self, limit: int = 100) -> MaintenanceResult:
        """Run one pass; call commerce.auto_recharge.process_due() separately to charge cards."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        name = "run_maintenance" if self._operator else "run_tenant_maintenance"
        rows = self._query(f"SELECT bursar.{name}(%s) AS maintenance_result", [limit])
        if not rows:
            raise TypeError("maintenance RPC returned no result")
        result = rows[0].get("maintenance_result")
        if isinstance(result, str):
            result = json.loads(result)
        return MaintenanceResult.model_validate(result)

"""Quantized credit totals and pricing evidence for a usage event."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict


class CostBreakdown(BaseModel):
    """The engine records the six-place operation charge in both operation_credits and total."""

    model_config = ConfigDict(extra="forbid")

    model_credits: Decimal
    tool_credits: Decimal
    search_credits: Decimal
    cache_savings: Decimal
    fixed_credits: Decimal
    operation_credits: Decimal
    total: Decimal
    breakdown: dict[str, Any]

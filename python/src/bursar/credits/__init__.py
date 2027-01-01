"""Credit operations — mirrors JS SDK's ``credits/`` subpackage."""

from __future__ import annotations

from bursar.credits.events import CreditEvent, CreditEventEmitter, CreditEventType
from bursar.credits.service import CreditsService
from bursar.credits.service_types import (
    BeginBilledOperationOptions,
    CanAffordOptions,
    CanAffordRequest,
    CreditsServiceOptions,
    ExactAmount,
    GrantSubscriptionCycleOptions,
    LowBalanceConfig,
    MetricsOrAmount,
    PostDeductionContext,
    ReserveOptions,
    RunBilledAsyncOptions,
    RunBilledOptions,
    SettleOptions,
)
from bursar.credits.store import CreditStore

__all__ = [
    "CanAffordOptions",
    "CanAffordRequest",
    "BeginBilledOperationOptions",
    "CreditsService",
    "CreditsServiceOptions",
    "ExactAmount",
    "CreditStore",
    "CreditEvent",
    "CreditEventEmitter",
    "CreditEventType",
    "GrantSubscriptionCycleOptions",
    "LowBalanceConfig",
    "MetricsOrAmount",
    "PostDeductionContext",
    "ReserveOptions",
    "RunBilledOptions",
    "RunBilledAsyncOptions",
    "SettleOptions",
]

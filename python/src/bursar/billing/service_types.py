"""Pydantic service options mirroring the JavaScript billing service types."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, SkipValidation

from bursar.billing.types import BillingEventHandler, BillingEventType
from bursar.credits.types import (
    GetUserPlanResult,
    SetUserPlanResult,
    UnsetUserPlanResult,
)
from bursar.shared.logger import Logger


@runtime_checkable
class BillingProvisioningPort(Protocol):
    def get_user_plan(self, user_id: str) -> GetUserPlanResult: ...

    def set_user_plan(
        self,
        user_id: str,
        plan_key: str,
        *,
        plan_assigned_at: datetime | None = None,
    ) -> SetUserPlanResult: ...

    def unset_user_plan(self, user_id: str) -> UnsetUserPlanResult: ...


class BillingServiceOptions(BaseModel):
    """Billing options.

    event_handlers receive subscription.created and checkout.completed even when
    stale; other events marked stale do not reach their callbacks.
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    event_handlers: dict[BillingEventType, BillingEventHandler] = Field(default_factory=dict)
    auto_select_entitlement_source: bool = Field(default=True, strict=True)
    logger: SkipValidation[Logger] | None = None


__all__ = [
    "BillingProvisioningPort",
    "BillingServiceOptions",
]

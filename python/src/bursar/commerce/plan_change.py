from __future__ import annotations

from typing import Literal, cast

from pydantic import BaseModel, ConfigDict

from bursar.commerce.errors import (
    CommerceResourceNotFoundError,
    MissingPlanChangePolicyError,
)
from bursar.commerce.types import PlanChangeClassification
from bursar.config import SubscriptionOffer
from bursar.config.types import BursarConfig, SubscriptionChangePolicy


class ClassifiedSubscriptionChange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    classification: PlanChangeClassification
    target_interval: Literal["day", "week", "month", "year"]
    shorter_interval: bool
    policy: SubscriptionChangePolicy | None = None


def classify_subscription_change(
    config: BursarConfig,
    current_plan: str,
    current_rank: int,
    current_interval_value: str | None,
    target_offer: SubscriptionOffer,
    current_interval_count: int | None = 1,
    same_offer: bool = True,
) -> ClassifiedSubscriptionChange:
    target_definition = config.plans.get(target_offer.plan)
    if target_definition is None:
        raise CommerceResourceNotFoundError("Target plan is absent from the catalog")
    current_interval = (
        current_interval_value.lower()
        if current_interval_value and current_interval_value.lower() in {"day", "week", "month", "year"}
        else None
    )
    target_interval_value = target_offer.billing_interval.unit
    if current_interval is None or target_interval_value not in {"day", "week", "month", "year"}:
        raise CommerceResourceNotFoundError("Subscription cadence is unknown")
    target_interval = cast(Literal["day", "week", "month", "year"], target_interval_value)
    interval_days = {"day": 1, "week": 7, "month": 30.4375, "year": 365.25}
    shorter_interval = interval_days[target_interval] * target_offer.billing_interval.count < interval_days[
        current_interval
    ] * (current_interval_count or 1)

    classification: PlanChangeClassification
    if (
        target_offer.plan == current_plan
        and target_interval == current_interval
        and target_offer.billing_interval.count == (current_interval_count or 1)
    ):
        classification = "unchanged" if same_offer else "lateral"
    elif target_definition.rank > current_rank:
        classification = "upgrade"
    elif target_definition.rank < current_rank:
        classification = "downgrade"
    elif target_offer.plan != current_plan:
        classification = "lateral"
    else:
        classification = "cadence_change"
    policy = (
        getattr(config.commerce.subscription_changes, classification)
        if classification != "unchanged" and config.commerce.subscription_changes is not None
        else None
    )
    if classification != "unchanged" and policy is None:
        raise MissingPlanChangePolicyError(classification)
    return ClassifiedSubscriptionChange(
        classification=classification,
        target_interval=target_interval,
        shorter_interval=shorter_interval,
        policy=policy,
    )

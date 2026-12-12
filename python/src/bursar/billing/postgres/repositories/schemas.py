"""Validated database row contracts for the PostgreSQL billing adapter."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator

from bursar.billing.types import BillingSubscriptionStatus


class ProjectedRow(BaseModel):
    """Validate the selected columns of a wider PostgreSQL result."""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)


class BillingOfferRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    plan_id: UUID
    catalog_revision_id: UUID
    offer_key: str = Field(min_length=1)
    plan_key: str = Field(min_length=1)
    billing_unit: Literal["day", "week", "month", "year"]
    billing_count: int = Field(gt=0)
    cycle_grant_amount: Decimal | None = Field(gt=0)
    cycle_grant_bucket_key: str | None = Field(min_length=1)
    cycle_grant_renewal: Literal["replace_previous", "accumulate"] | None

    @model_validator(mode="after")
    def validate_cycle_grant(self) -> Self:
        fields = (
            self.cycle_grant_amount,
            self.cycle_grant_bucket_key,
            self.cycle_grant_renewal,
        )
        if any(value is None for value in fields) != all(value is None for value in fields):
            raise ValueError("cycle grant fields must either all be set or all be null")
        return self


class BillingTopupRow(ProjectedRow):
    id: UUID
    topup_key: str = Field(min_length=1)
    credits_per_unit: Decimal = Field(gt=0)
    bucket_key: str = Field(min_length=1)
    amount_minor: int = Field(ge=0)
    tax_behavior: Literal["inclusive", "exclusive", "unspecified"]
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    min_quantity: int = Field(gt=0)
    max_quantity: int = Field(gt=0)
    default_quantity: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_quantity_bounds(self) -> Self:
        if self.max_quantity < self.min_quantity:
            raise ValueError("max_quantity is below min_quantity")
        if not self.min_quantity <= self.default_quantity <= self.max_quantity:
            raise ValueError("default_quantity is outside the configured range")
        return self


class PersistedSubscriptionRow(ProjectedRow):
    id: UUID
    subject_id: UUID
    provider: str = Field(min_length=1)
    provider_subscription_id: str = Field(min_length=1)
    provider_customer_id: str | None = Field(min_length=1)
    offer_id: UUID
    catalog_revision_id: UUID
    status: BillingSubscriptionStatus
    current_period_start: AwareDatetime | None
    current_period_end: AwareDatetime | None
    trial_end: AwareDatetime | None
    cancel_at: AwareDatetime | None
    ended_at: AwareDatetime | None
    cancel_at_period_end: StrictBool
    grace_ends_at: AwareDatetime | None
    grace_expired_at: AwareDatetime | None
    provider_updated_at: AwareDatetime
    metadata: dict[str, Any]


class SubscriptionRow(PersistedSubscriptionRow):
    offer_key: str = Field(min_length=1)
    plan_id: UUID
    plan_key: str = Field(min_length=1)
    billing_unit: Literal["day", "week", "month", "year"]
    billing_count: int = Field(gt=0)
    cycle_grant_amount: Decimal | None = None


class BillingEventRow(ProjectedRow):
    event_id: UUID | None
    status: Literal[
        "claimed",
        "duplicate",
        "busy",
        "invalid_request",
        "idempotency_conflict",
        "max_retries_exceeded",
    ] = Field(validation_alias="result")
    claim_token: UUID | None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if self.status == "claimed":
            if self.event_id is None or self.claim_token is None:
                raise ValueError("claimed billing event requires event_id and claim_token")
        elif self.claim_token is not None:
            raise ValueError("unclaimed billing event cannot expose a claim_token")
        if self.status == "invalid_request" and self.event_id is not None:
            raise ValueError("invalid billing event request cannot identify a stored event")
        if self.status not in {"claimed", "invalid_request"} and self.event_id is None:
            raise ValueError("stored billing event outcome requires event_id")
        return self


class BillingPaymentRow(ProjectedRow):
    id: UUID
    provider: str = Field(min_length=1)
    provider_payment_id: str = Field(min_length=1)
    provider_invoice_id: str | None
    subject_id: UUID
    amount_minor: int = Field(ge=0)
    tax_minor: int = Field(ge=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    purpose: Literal["subscription", "credit_topup"]
    status: Literal["pending", "succeeded", "failed", "canceled"]
    provider_updated_at: AwareDatetime
    metadata: dict[str, Any]

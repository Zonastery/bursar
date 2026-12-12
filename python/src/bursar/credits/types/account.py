"""Credit account types — mirrors JS SDK's ``credits/types/account.ts``."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bursar.shared.idempotency import StableKey


class CreditMetadata(BaseModel, extra="allow"):
    model_config = ConfigDict(validate_by_name=True)

    @model_validator(mode="before")
    @classmethod
    def reject_conflicting_aliases(cls, value: Any) -> Any:
        if isinstance(value, dict):
            value = dict(value)
            for name, field in cls.model_fields.items():
                alias = field.serialization_alias
                if alias is None:
                    continue
                if name in value and alias in value:
                    if value[name] is not None and value[alias] is not None and value[name] != value[alias]:
                        raise ValueError(f"conflicting metadata fields: {name} and {alias}")
                    if value[alias] is None:
                        value[alias] = value[name]
                    del value[name]
        return value

    operation: str | None = None
    measures: dict[str, Any] | None = None
    dimensions: dict[str, str | Decimal | bool] | None = None
    breakdown_total: str | None = Field(
        default=None, validation_alias="breakdownTotal", serialization_alias="breakdownTotal"
    )
    reference_type: str | None = Field(
        default=None, validation_alias="referenceType", serialization_alias="referenceType"
    )
    reference_id: str | None = Field(default=None, validation_alias="referenceId", serialization_alias="referenceId")
    idempotency_key: str | None = None
    provider_request_id: str | None = Field(
        default=None, max_length=512, validation_alias="providerRequestId", serialization_alias="providerRequestId"
    )
    trace_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{32}$", validation_alias="traceId", serialization_alias="traceId"
    )
    span_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{16}$", validation_alias="spanId", serialization_alias="spanId"
    )


class BalanceResult(BaseModel):
    user_id: str
    balance: Decimal
    lifetime_purchased: Decimal


class AddCreditsResult(BaseModel):
    entry_id: str
    user_id: str
    amount: Decimal
    new_balance: Decimal
    lifetime_purchased: Decimal
    # Positive postings expose their destination bucket. Debits may span lots.
    bucket: str | None
    idempotent: bool = False


class AvailableResult(BaseModel):
    user_id: str
    balance: Decimal
    reserved: Decimal
    available: Decimal


class DeductionResult(BaseModel):
    entry_id: str | None
    usage_charge_id: str | None = None
    user_id: str
    amount: Decimal
    balance_after: Decimal | None
    allowance_consumed: Decimal
    idempotent: bool
    error: str | None = None
    bucket_breakdown: dict[str, Decimal] | None = None


class RefundResult(BaseModel):
    refund_entry_id: str | None
    original_entry_id: str
    user_id: str | None
    amount: Decimal | None
    new_balance: Decimal | None
    error: str | None = None
    bucket_breakdown: dict[str, Decimal] | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> RefundResult:
        if self.error is None and (
            self.refund_entry_id is None or self.user_id is None or self.amount is None or self.new_balance is None
        ):
            raise ValueError("successful refunds require identity, amount, and balance fields")
        if self.error is not None and self.refund_entry_id is not None:
            raise ValueError("failed refunds cannot expose a committed refund_entry_id")
        return self


class RevokeCreditsResult(BaseModel):
    """Credits removed from all remaining lots created by one ledger operation."""

    user_id: str
    entry_type: str
    revoked: Decimal
    balance_after: Decimal


class CanAffordResult(BaseModel):
    affordable: bool
    spendable: Decimal
    worst_case: Decimal
    reason: str | None = None


class AllowanceResult(BaseModel):
    plan_id: str
    allowance_remaining: Decimal
    period_start: str
    period_end: str


class BucketBalance(BaseModel):
    bucket_key: str
    label: str
    priority: int
    expires: bool
    balance: Decimal


class BucketBalancesResult(BaseModel):
    user_id: str
    buckets: list[BucketBalance]
    total_balance: Decimal


BillingMode = Literal["strict", "overdraft"]


class BucketDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str
    priority: int
    expires: bool
    ttl_days: int | None = None
    default: bool = False
    allow_overdraft: bool = False

    @model_validator(mode="after")
    def _derive_expires(self) -> BucketDefinition:
        if self.ttl_days is not None and self.ttl_days <= 0:
            raise ValueError("ttl_days must be greater than zero")
        if self.ttl_days is not None and self.expires is False:
            raise ValueError("expires cannot be false when ttl_days is set")
        if self.ttl_days is not None:
            self.expires = True
        return self


class SetUserPlanResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    plan_id: str
    plan_key: str
    plan_assigned_at: datetime
    assignment_state: Literal["applied", "scheduled"]


class UnsetUserPlanResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str


class PlanMigrationStartResult(BaseModel):
    migration_id: str


class PlanMigrationBatchResult(BaseModel):
    migrated: int
    done: bool
    next_cursor: str | None = None


class DeductWithAllowanceOptions(BaseModel):
    idempotency_key: StableKey
    operation: str | None = None
    feature: str | None = None
    model: str | None = None
    region: str | None = None
    measures: dict[str, Any] | None = None
    dimensions: dict[str, Any] | None = None
    metadata: CreditMetadata | None = None

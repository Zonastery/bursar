"""Authoritative Bursar configuration contract — Pydantic model types.

Mirrors the JS SDK's ``config/types.ts`` (the bulk of the configuration
type definitions). Semantic checks that JSON Schema cannot express
(references, units, and expression variables) live here.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    WithJsonSchema,
    field_validator,
    model_validator,
)
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue
from pydantic_core import PydanticCustomError, core_schema

from bursar.errors import ConfigError as ConfigError
from bursar.shared.numbers import (
    NonNegativeSafeInteger,
    SafeInteger,
)

IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_]*$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
REGION_RE = re.compile(r"^[A-Z]{2}(?:-[A-Z0-9]{1,3})?$")
DECIMAL_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")


def _parse_decimal_string(value: Any) -> Decimal:
    if not isinstance(value, str) or not DECIMAL_RE.fullmatch(value):
        raise PydanticCustomError("decimal_string", "must be a base-10 decimal string")
    return Decimal(value)


def _canonical_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if Decimal(text) == 0 else text


DecimalValue = Annotated[
    Decimal,
    BeforeValidator(_parse_decimal_string),
    PlainSerializer(_canonical_decimal, return_type=str),
    WithJsonSchema({"type": "string", "pattern": DECIMAL_RE.pattern, "examples": ["10.5"]}),
]


def _validate_stored_credit(value: Decimal) -> Decimal:
    # PostgreSQL stores credits as numeric(20, 6); trailing zeroes are exact.
    digits = list(value.as_tuple().digits)
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int):
        raise ValueError("must be finite")
    while digits and digits[-1] == 0:
        digits.pop()
        exponent += 1
    if value.copy_abs() >= Decimal("100000000000000") or (digits and exponent < -6):
        raise ValueError("must fit the stored credit range with at most six decimal places")
    return value


StoredCredit = Annotated[DecimalValue, AfterValidator(_validate_stored_credit)]
PositiveInt32 = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
NonNegativeInt32 = Annotated[int, Field(strict=True, ge=0, le=2147483647)]
Int32 = Annotated[int, Field(strict=True, ge=-2147483648, le=2147483647)]


FeatureValue = bool | SafeInteger | str


def _validate_identifier(value: str, path: str) -> None:
    if not IDENTIFIER_RE.fullmatch(value):
        raise PydanticCustomError(
            "invalid_identifier",
            "{path} must be a non-empty snake_case identifier",
            {"path": path},
        )


def _validate_map_keys(values: dict[str, Any], path: str) -> None:
    for key in values:
        _validate_identifier(key, f"{path}.{key}")


def _parse_timestamp(value: object) -> object:
    # Strict Python-mode validation receives strings from JSON and YAML loaders.
    return datetime.fromisoformat(value) if isinstance(value, str) else value


ConfigTimestamp = Annotated[AwareDatetime, BeforeValidator(_parse_timestamp)]


def _validate_timezone(value: str, path: str) -> str:
    try:
        ZoneInfo(value)
    except ZoneInfoNotFoundError as exc:
        raise PydanticCustomError("invalid_timezone", "{path} must be a valid IANA timezone", {"path": path}) from exc
    return value


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Duration(StrictModel):
    unit: Literal["second", "minute", "hour", "day", "week"]
    count: PositiveInt32


class BillingInterval(StrictModel):
    unit: Literal["day", "week", "month", "year"]
    count: PositiveInt32 = 1


class CalendarWindow(StrictModel):
    type: Literal["calendar"]
    unit: Literal["day", "week", "month", "year"]
    count: PositiveInt32 = 1
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        return _validate_timezone(value, "window.timezone")


class RollingWindow(StrictModel):
    type: Literal["rolling"]
    duration: Duration


class PlanAssignmentWindow(StrictModel):
    type: Literal["plan_assignment"]
    interval: BillingInterval
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        return _validate_timezone(value, "window.timezone")


Window = Annotated[CalendarWindow | RollingWindow | PlanAssignmentWindow, Field(discriminator="type")]


class Availability(StrictModel):
    starts_at: ConfigTimestamp | None = None
    ends_at: ConfigTimestamp | None = None
    regions: list[str] = Field(default_factory=list)

    @field_validator("regions")
    @classmethod
    def validate_regions(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("availability.regions must not contain duplicates")
        if any(not REGION_RE.fullmatch(value) for value in values):
            raise ValueError("availability.regions must contain uppercase ISO-style region codes")
        return values

    @model_validator(mode="after")
    def validate_range(self) -> Availability:
        if self.starts_at is not None and self.ends_at is not None and self.ends_at <= self.starts_at:
            raise ValueError("availability.ends_at must be later than starts_at")
        return self


class NeverExpiry(StrictModel):
    type: Literal["never"]


class AfterGrantExpiry(StrictModel):
    type: Literal["after_grant"]
    interval: BillingInterval
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        return _validate_timezone(value, "expiry.timezone")


class EndOfWindowExpiry(StrictModel):
    type: Literal["end_of_window"]
    window: CalendarWindow | PlanAssignmentWindow


class FixedExpiry(StrictModel):
    type: Literal["fixed_at"]
    at: ConfigTimestamp


class SubscriptionEndExpiry(StrictModel):
    type: Literal["subscription_end"]


ExpiryPolicy = Annotated[
    NeverExpiry | AfterGrantExpiry | EndOfWindowExpiry | FixedExpiry | SubscriptionEndExpiry,
    Field(discriminator="type"),
]


class MeasureDefinition(StrictModel):
    unit: str
    default: DecimalValue | None = Field(default=None, ge=0)

    @field_validator("unit")
    @classmethod
    def validate_unit(cls, value: str) -> str:
        _validate_identifier(value, "measure.unit")
        return value


class DimensionDefinition(StrictModel):
    type: Literal["string", "number", "boolean"]
    required: bool = True


MatcherScalar = str | Annotated[Decimal, WithJsonSchema({"type": "string"})] | bool


class EqualMatcher(StrictModel):
    op: Literal["eq"]
    value: MatcherScalar


class InMatcher(StrictModel):
    op: Literal["in"]
    values: list[MatcherScalar] = Field(min_length=1)


class NotInMatcher(StrictModel):
    op: Literal["not_in"]
    values: list[MatcherScalar] = Field(min_length=1)


class PrefixMatcher(StrictModel):
    op: Literal["prefix"]
    value: str = Field(min_length=1)


class RangeMatcher(StrictModel):
    op: Literal["range"]
    gt: DecimalValue | None = None
    gte: DecimalValue | None = None
    lt: DecimalValue | None = None
    lte: DecimalValue | None = None

    @model_validator(mode="after")
    def validate_bounds(self) -> RangeMatcher:
        if self.gt is None and self.gte is None and self.lt is None and self.lte is None:
            raise ValueError("range matcher requires at least one bound")
        if self.gt is not None and self.gte is not None:
            raise ValueError("range matcher cannot combine gt and gte")
        if self.lt is not None and self.lte is not None:
            raise ValueError("range matcher cannot combine lt and lte")
        lower = self.gt if self.gt is not None else self.gte
        upper = self.lt if self.lt is not None else self.lte
        if lower is not None and upper is not None and lower >= upper:
            raise ValueError("range matcher lower bound must be less than upper bound")
        return self


DimensionMatcher = Annotated[
    EqualMatcher | InMatcher | NotInMatcher | PrefixMatcher | RangeMatcher,
    Field(discriminator="op"),
]


class FlatCharge(StrictModel):
    type: Literal["flat"]
    amount: DecimalValue = Field(ge=0)


class PerUnitCharge(StrictModel):
    type: Literal["per_unit"]
    measure: str
    rate: DecimalValue = Field(
        ge=0,
        description="Credits charged for each unit_size units of the selected measure.",
    )
    unit_size: DecimalValue = Field(
        default=Decimal("1"),
        gt=0,
        description="Number of measure units represented by one rate unit; use 1000000 for per-million-token rates.",
    )


class PackageCharge(StrictModel):
    type: Literal["package"]
    measure: str
    units: DecimalValue = Field(gt=0)
    amount: DecimalValue = Field(ge=0)
    rounding: Literal["ceil", "floor", "nearest"] = "ceil"


class GraduatedTier(StrictModel):
    up_to: DecimalValue | None = Field(default=None, gt=0)
    rate: DecimalValue = Field(ge=0)


def _validate_tiers(tiers: list[GraduatedTier]) -> list[GraduatedTier]:
    previous: Decimal | None = None
    for index, tier in enumerate(tiers):
        if (tier.up_to is None) != (index == len(tiers) - 1):
            raise ValueError("graduated tiers must end with exactly one open-ended tier")
        if previous is not None and tier.up_to is not None and tier.up_to <= previous:
            raise ValueError("graduated tier bounds must be strictly increasing")
        previous = tier.up_to
    return tiers


_Tiers = Annotated[list[GraduatedTier], Field(min_length=1), AfterValidator(_validate_tiers)]


class GraduatedCharge(StrictModel):
    type: Literal["graduated"]
    measure: str
    tiers: _Tiers


class VolumeCharge(StrictModel):
    type: Literal["volume"]
    measure: str
    tiers: _Tiers


class ExpressionCharge(StrictModel):
    type: Literal["expression"]
    formula: str = Field(min_length=1)


class SumCharge(StrictModel):
    type: Literal["sum"]
    components: list[Charge] = Field(min_length=1)


Charge = Annotated[
    FlatCharge | PerUnitCharge | PackageCharge | GraduatedCharge | VolumeCharge | ExpressionCharge | SumCharge,
    Field(discriminator="type"),
]


class PriceRule(StrictModel):
    when: dict[str, DimensionMatcher] = Field(min_length=1)
    charge: Charge


class OperationPricing(StrictModel):
    model_config = ConfigDict(
        json_schema_extra={
            "anyOf": [
                {"required": ["charge"], "properties": {"charge": {"type": "object"}}},
                {"required": ["rules"], "properties": {"rules": {"minItems": 1}}},
            ]
        }
    )

    rules: list[PriceRule] = Field(default_factory=list)
    charge: Charge | None = None

    @model_validator(mode="after")
    def validate_price(self) -> OperationPricing:
        if not self.rules and self.charge is None:
            raise ValueError("operation price requires rules or charge")
        return self


Exposure = bool | Annotated[str, Field(pattern=IDENTIFIER_RE.pattern)]


class CapacityExposure(StrictModel):
    model_config = ConfigDict(serialize_by_alias=True)
    name: str = Field(alias="as", pattern=IDENTIFIER_RE.pattern)
    kind: Literal["capacity"]


class OperationDefinition(StrictModel):
    expose: Exposure | None = None
    measures: dict[str, MeasureDefinition] = Field(default_factory=dict)
    dimensions: dict[str, DimensionDefinition] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_names(self) -> OperationDefinition:
        _validate_map_keys(self.measures, "pricing.operations.*.measures")
        _validate_map_keys(self.dimensions, "pricing.operations.*.dimensions")
        overlap = set(self.measures) & set(self.dimensions)
        if overlap:
            raise ValueError(f"operation reuses names as measures and dimensions: {sorted(overlap)}")
        return self


class RateCard(StrictModel):
    extends: str | None = None
    operations: dict[str, OperationPricing] = Field(default_factory=dict)


class BucketDefinition(StrictModel):
    priority: NonNegativeInt32
    expiry: ExpiryPolicy = Field(default_factory=lambda: NeverExpiry(type="never"))


class GrantEligibility(StrictModel):
    plans: list[str] = Field(default_factory=list)
    regions: list[str] = Field(default_factory=list)

    @field_validator("regions")
    @classmethod
    def validate_regions(cls, values: list[str]) -> list[str]:
        if any(not REGION_RE.fullmatch(value) for value in values):
            raise ValueError("grant eligibility regions must contain uppercase ISO-style region codes")
        if len(values) != len(set(values)):
            raise ValueError("grant eligibility regions must not contain duplicates")
        return values


class GrantAward(StrictModel):
    recipient: Literal["subject", "referrer"] = "subject"
    amount: StoredCredit = Field(gt=0)
    bucket: str
    expiry: ExpiryPolicy | None = None


class GrantProgram(StrictModel):
    model_config = ConfigDict(
        json_schema_extra={
            "if": {"properties": {"trigger": {"const": "account_created"}}, "required": ["trigger"]},
            "then": {
                "properties": {
                    "idempotency_scope": {"const": "subject"},
                    "max_awards_per_subject": {"const": 1},
                }
            },
        }
    )

    trigger: Literal["account_created", "referral_completed", "promo_code_redeemed", "manual"]
    awards: list[GrantAward] = Field(min_length=1)
    availability: Availability | None = None
    eligibility: GrantEligibility = Field(default_factory=GrantEligibility)
    max_awards_per_subject: PositiveInt32 = Field(
        default=1, description="Account-created programs must award at most once per subject."
    )
    idempotency_scope: Literal["subject", "event"] = Field(
        default="subject", description="Account-created programs must use subject scope."
    )

    @model_validator(mode="after")
    def validate_recipients(self) -> GrantProgram:
        if self.trigger == "account_created" and (
            self.idempotency_scope != "subject" or self.max_awards_per_subject != 1
        ):
            raise ValueError("account_created requires subject scope and one award per subject")
        if self.trigger != "referral_completed" and any(award.recipient == "referrer" for award in self.awards):
            raise ValueError("referrer awards require trigger: referral_completed")
        return self


class CreditDisplay(StrictModel):
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    units_per_major: DecimalValue = Field(gt=0)


class CreditsConfig(StrictModel):
    buckets: dict[str, BucketDefinition] = Field(default_factory=dict)
    default_bucket: str | None = None
    grant_programs: dict[str, GrantProgram] = Field(default_factory=dict)
    display: CreditDisplay | None = None


class BooleanFeature(StrictModel):
    expose: Exposure | None = None
    type: Literal["boolean"]
    default: bool


class EnumFeature(StrictModel):
    type: Literal["enum"]
    values: list[str] = Field(min_length=1)
    default: str

    @model_validator(mode="after")
    def validate_default(self) -> EnumFeature:
        if len(self.values) != len(set(self.values)):
            raise ValueError("enum feature values must be unique")
        if self.default not in self.values:
            raise ValueError("enum feature default must be one of values")
        return self


class IntegerFeature(StrictModel):
    expose: CapacityExposure | Literal[False] | None = None
    type: Literal["integer"]
    default: SafeInteger
    minimum: SafeInteger | None = None
    maximum: SafeInteger | None = None

    @field_validator("expose", mode="before")
    @classmethod
    def strict_exposure(cls, value: object) -> object:
        # Literal[False] would also match numeric zero under Python equality.
        if value is not None and value is not False and not isinstance(value, dict | CapacityExposure):
            raise ValueError("integer exposure requires false or a capacity descriptor")
        return value

    @model_validator(mode="after")
    def validate_bounds(self) -> IntegerFeature:
        if self.expose and self.default < 0:
            raise ValueError("capacity default must be nonnegative")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("integer feature minimum cannot exceed maximum")
        if self.minimum is not None and self.default < self.minimum:
            raise ValueError("integer feature default is below minimum")
        if self.maximum is not None and self.default > self.maximum:
            raise ValueError("integer feature default exceeds maximum")
        return self


class StringFeature(StrictModel):
    type: Literal["string"]
    default: str
    pattern: str | None = None

    @field_validator("pattern")
    @classmethod
    def validate_pattern(cls, value: str | None) -> str | None:
        if value is not None:
            re.compile(value)
        return value

    @model_validator(mode="after")
    def validate_default_pattern(self) -> StringFeature:
        if self.pattern is not None and re.search(self.pattern, self.default) is None:
            raise ValueError("string feature default does not match pattern")
        return self


FeatureDefinition = Annotated[
    BooleanFeature | EnumFeature | IntegerFeature | StringFeature,
    Field(discriminator="type"),
]


class EntitlementsConfig(StrictModel):
    features: dict[str, FeatureDefinition] = Field(default_factory=dict)


class PlanConcurrency(StrictModel):
    max_in_flight: Annotated[int, Field(strict=True, ge=1, le=2147483647)] | None = None
    operations: dict[str, Annotated[int, Field(strict=True, ge=1, le=2147483647)]] = Field(default_factory=dict)


class CreditAllowance(StrictModel):
    amount: StoredCredit = Field(ge=0)
    priority: NonNegativeInt32 = Field(
        default=0,
        description="Spend priority shared with credit buckets. Lower values are used first.",
    )
    window: Window


class QuotaDefinition(StrictModel):
    operation: str
    measure: str
    limit: StoredCredit = Field(ge=0)
    window: Window
    enforcement: Literal["block", "allow"]
    emit_at_percent: list[int] = Field(default_factory=lambda: [100])

    @field_validator("emit_at_percent")
    @classmethod
    def validate_thresholds(cls, values: list[int]) -> list[int]:
        if any(value < 1 or value > 100 for value in values):
            raise ValueError("quota event thresholds must be between 1 and 100")
        if values != sorted(set(values)):
            raise ValueError("quota event thresholds must be unique and increasing")
        return values


PlanRolloutStrategy = Literal["immediate", "next_renewal", "new_assignments_only"]


class PlanEvolution(StrictModel):
    default_rollout: PlanRolloutStrategy = Field(
        description=(
            "Default adoption timing for existing assignments when a newer catalog revision "
            "changes this plan. A catalog activation may override it for one release."
        )
    )


class PlanDefinition(StrictModel):
    display_name: str = Field(min_length=1)
    rank: NonNegativeSafeInteger = Field(
        default=0,
        description="Public catalog ordering. Lower ranks appear first; ties are ordered by plan key.",
    )
    description: str | None = None
    rate_card: str | None = None
    allowed_operations: Literal["all", "none"] | Annotated[list[str], Field(min_length=1)] = Field(
        default="none", description="Allow all, none, or a nonempty list of operations; omission denies all."
    )
    features: dict[str, FeatureValue] = Field(default_factory=dict)
    credit_allowance: CreditAllowance | None = None
    quotas: dict[str, QuotaDefinition] = Field(default_factory=dict)
    credit_line: StoredCredit | None = Field(
        default=None, gt=0, description="Maximum credits available below zero; omission requires prepaid spending."
    )
    concurrency: PlanConcurrency | None = Field(
        default=None,
        description="Concurrent lease limits: operation-specific pools are separate from the shared pool.",
    )
    evolution: PlanEvolution | None = Field(
        default=None,
        description=(
            "Catalog evolution defaults. When omitted, subscription-backed plans use "
            "next_renewal and other plans use immediate; canonical output materializes the default."
        ),
    )


class StripeProvider(StrictModel):
    type: Literal["stripe"]


class DodoProvider(StrictModel):
    type: Literal["dodo"]


class PaddleProvider(StrictModel):
    type: Literal["paddle"]


class CustomProvider(StrictModel):
    type: Literal["custom"]
    adapter: str = Field(min_length=1)


ProviderDefinition = Annotated[
    StripeProvider | DodoProvider | PaddleProvider | CustomProvider, Field(discriminator="type")
]


# IDs retain their complete financial-environment bindings in the catalog.
ProviderId = (
    Annotated[str, Field(min_length=1)]
    | Annotated[dict[Literal["test", "live", "sandbox"], Annotated[str, Field(min_length=1)]], Field(min_length=1)]
)


class StripePriceReference(StrictModel):
    type: Literal["stripe_price"] = "stripe_price"
    price_id: ProviderId = Field(
        description="Provider ID or test/live/sandbox mapping; resolved when using a provider in that environment."
    )


class PaddlePriceReference(StrictModel):
    type: Literal["paddle_price"] = "paddle_price"
    price_id: ProviderId = Field(
        description="Provider ID or test/live/sandbox mapping; resolved when using a provider in that environment."
    )


class DodoProductReference(StrictModel):
    type: Literal["dodo_product"] = "dodo_product"
    product_id: ProviderId = Field(
        description="Provider ID or test/live/sandbox mapping; resolved when using a provider in that environment."
    )


class CustomObjectReference(StrictModel):
    type: Literal["custom_object"]
    object_kind: Literal["subscription", "one_time"]
    external_id: ProviderId = Field(
        description="Provider ID or test/live/sandbox mapping; resolved when using a provider in that environment."
    )


ProviderReference = StripePriceReference | DodoProductReference | PaddlePriceReference | CustomObjectReference


class OfferPrice(StrictModel):
    amount_minor: NonNegativeSafeInteger
    currency: str
    tax_behavior: Literal["inclusive", "exclusive", "unspecified"] = "unspecified"

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        if not CURRENCY_RE.fullmatch(value):
            raise ValueError("offer currency must be an uppercase ISO-4217 code")
        return value


class OfferBase(StrictModel):
    display_name: str = Field(min_length=1)
    description: str | None = None
    sort_order: Int32 = 0
    availability: Availability | None = None
    price: OfferPrice
    providers: dict[str, ProviderReference] = Field(min_length=1)


class CycleGrant(StrictModel):
    amount: StoredCredit = Field(gt=0)
    bucket: str
    renewal: Literal["replace_previous", "accumulate"]
    expiry: ExpiryPolicy = Field(default_factory=lambda: SubscriptionEndExpiry(type="subscription_end"))


class SubscriptionOffer(OfferBase):
    type: Literal["subscription"]
    plan: str
    billing_interval: BillingInterval
    trial: BillingInterval | None = None
    cycle_grant: CycleGrant | None = None


class QuantityBounds(StrictModel):
    minimum: PositiveInt32 = 1
    maximum: PositiveInt32 = 1
    default: PositiveInt32 = 1

    @model_validator(mode="after")
    def validate_bounds(self) -> QuantityBounds:
        if self.minimum > self.maximum:
            raise ValueError("quantity minimum cannot exceed maximum")
        if self.default < self.minimum or self.default > self.maximum:
            raise ValueError("quantity default must be within minimum and maximum")
        return self


class TopupOffer(OfferBase):
    type: Literal["topup"]
    credits_per_unit: StoredCredit = Field(gt=0)
    quantity: QuantityBounds = Field(default_factory=QuantityBounds)
    bucket: str
    expiry: ExpiryPolicy | None = None
    extends_previous: bool = False


CommerceOffer = Annotated[SubscriptionOffer | TopupOffer, Field(discriminator="type")]


class DecimalRange(StrictModel):
    minimum: StoredCredit = Field(ge=0)
    maximum: StoredCredit = Field(ge=0)
    default: StoredCredit = Field(ge=0)

    @model_validator(mode="after")
    def validate_bounds(self) -> DecimalRange:
        if not self.minimum <= self.default <= self.maximum:
            raise ValueError("decimal range requires minimum <= default <= maximum")
        return self


class IntegerRange(StrictModel):
    minimum: PositiveInt32
    maximum: PositiveInt32
    default: PositiveInt32

    @model_validator(mode="after")
    def validate_bounds(self) -> IntegerRange:
        if not self.minimum <= self.default <= self.maximum:
            raise ValueError("integer range requires minimum <= default <= maximum")
        return self


class AutoRechargeLimits(StrictModel):
    max_purchases: PositiveInt32
    window: CalendarWindow | RollingWindow
    cooldown: Duration
    max_consecutive_failures: PositiveInt32 = 3


class AutoRechargeGuardrails(StrictModel):
    eligible_topups: list[str] = Field(min_length=1)
    balance_below: DecimalRange
    quantity: IntegerRange
    limits: AutoRechargeLimits


class SubscriptionChangePolicy(StrictModel):
    effective: Literal["immediate", "renewal"]
    proration: Literal["prorated", "none"]
    payment_failure: Literal["prevent_change", "apply_change"] = "prevent_change"


class SubscriptionChanges(StrictModel):
    upgrade: SubscriptionChangePolicy | None = None
    downgrade: SubscriptionChangePolicy | None = None
    lateral: SubscriptionChangePolicy | None = None
    cadence_change: SubscriptionChangePolicy | None = None


class CommerceConfig(StrictModel):
    providers: dict[str, ProviderDefinition] = Field(default_factory=dict)
    offers: dict[str, CommerceOffer] = Field(default_factory=dict)
    subscription_changes: SubscriptionChanges | None = Field(
        default=None,
        description=(
            "When a plan change takes effect. By default upgrades and changes between equal plans apply at once with "
            "proration, downgrades and new billing intervals at the renewal. Paddle cannot wait for the renewal, so "
            "there every change applies at once."
        ),
    )
    auto_recharge: AutoRechargeGuardrails | None = None


class PricingConfig(StrictModel):
    operations: dict[str, OperationDefinition]
    rate_cards: dict[str, RateCard] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_pricing(self) -> PricingConfig:
        if not self.operations:
            raise ValueError("pricing.operations must not be empty")
        if not self.rate_cards:
            raise ValueError("pricing.rate_cards must not be empty")
        _validate_map_keys(self.operations, "pricing.operations")
        _validate_map_keys(self.rate_cards, "pricing.rate_cards")
        return self

    def operation_pricing(self, card_key: str, operation: str) -> OperationPricing | None:
        """Select the nearest price for both plan authorization and runtime quotes."""
        seen: set[str] = set()
        while True:
            if card_key in seen:
                raise ConfigError(f"pricing rate-card inheritance cycle includes '{card_key}'")
            seen.add(card_key)
            card = self.rate_cards[card_key]
            if operation in card.operations:
                return card.operations[operation]
            if card.extends is None:
                return None
            card_key = card.extends

    def resolves_operation(self, card_key: str, operation: str) -> bool:
        return self.operation_pricing(card_key, operation) is not None


class CatalogConfig(StrictModel):
    default_plan: str | None = None
    past_due_grace: Duration = Field(
        default_factory=lambda: Duration(unit="day", count=7),
        description="How long a subscriber keeps the plan after a failed renewal.",
    )
    subscription_end_plan: str | None = Field(
        default=None,
        description=("Plan assigned when a subscription ends; defaults to the default plan."),
    )


SumCharge.model_rebuild()


class BursarConfig(StrictModel):
    version: Literal[1]
    catalog: CatalogConfig = Field(
        default_factory=CatalogConfig,
        description="Catalog-wide publication settings such as the default signup plan.",
    )
    pricing: PricingConfig | None = Field(
        default=None,
        description="Usage operations, their measures and dimensions, and reusable rate cards.",
    )
    credits: CreditsConfig = Field(
        default_factory=CreditsConfig,
        description="Credit buckets, grants, and optional display conversion.",
    )
    entitlements: EntitlementsConfig = Field(
        default_factory=EntitlementsConfig,
        description="Typed feature definitions referenced by plan feature values.",
    )
    plans: dict[str, PlanDefinition] = Field(
        default_factory=dict,
        description="Product plans keyed by stable snake_case identifiers.",
    )
    commerce: CommerceConfig = Field(
        default_factory=CommerceConfig,
        description="Payment providers, subscription and top-up offers, and purchase guardrails.",
    )

    @field_validator("version", mode="before")
    @classmethod
    def strict_version(cls, value: object) -> object:
        # JSON Schema considers 1.0 an integer, but not the boolean True.
        if isinstance(value, bool) or not isinstance(value, int | float) or value != 1:
            raise ValueError("version must be the integer 1")
        return value

    @model_validator(mode="after")
    def unique_exposures(self) -> BursarConfig:
        names: set[str] = set()
        operations = self.pricing.operations if self.pricing else {}
        for key, definition in [*operations.items(), *self.entitlements.features.items()]:
            if not isinstance(definition, OperationDefinition | BooleanFeature | IntegerFeature):
                continue
            exposure = definition.expose
            if not exposure:
                continue
            name = exposure.name if isinstance(exposure, CapacityExposure) else key if exposure is True else exposure
            if name in names:
                raise ValueError(f"duplicate public entitlement '{name}'")
            names.add(name)
        return self


class _StandardJsonSchema(GenerateJsonSchema):
    def tagged_union_schema(self, schema: core_schema.TaggedUnionSchema) -> JsonSchemaValue:
        # The oneOf branches already enforce their const tags; the OpenAPI
        # discriminator annotation is unnecessary for JSON Schema validators.
        result = super().tagged_union_schema(schema)
        result.pop("discriminator", None)
        return result


class _CanonicalJsonSchema(_StandardJsonSchema):
    """Defaults are written out; nullable values are omitted instead of null."""

    def field_is_required(
        self, field: core_schema.ModelField | core_schema.DataclassField | core_schema.TypedDictField, total: bool
    ) -> bool:
        schema = field["schema"]
        has_default = schema["type"] == "default" and (schema.get("default") is not None or "default_factory" in schema)
        return has_default or super().field_is_required(field, total)

    def nullable_schema(self, schema: core_schema.NullableSchema) -> JsonSchemaValue:
        return self.generate_inner(schema["schema"])


def _config_json_schema(generator: type[GenerateJsonSchema]) -> dict[str, Any]:
    """Build a catalog schema with the shared storage constraints."""
    schema = BursarConfig.model_json_schema(schema_generator=generator)
    # These fields are projected to PostgreSQL integer columns. Keep bigint
    # money fields and JSON-only feature/plan integers at their safe-JS limits.
    int4_fields = {
        "PlanConcurrency": ("max_in_flight",),
        "BucketDefinition": ("priority",),
        "CreditAllowance": ("priority",),
        "BillingInterval": ("count",),
        "CalendarWindow": ("count",),
        "Duration": ("count",),
        "GrantProgram": ("max_awards_per_subject",),
        "AutoRechargeLimits": ("max_purchases", "max_consecutive_failures"),
        "IntegerRange": ("minimum", "maximum", "default"),
        "QuantityBounds": ("minimum", "maximum", "default"),
        "SubscriptionOffer": ("sort_order",),
        "TopupOffer": ("sort_order",),
    }
    for definition, fields in int4_fields.items():
        for field in fields:
            prop = schema["$defs"][definition]["properties"][field]
            integer = next((item for item in prop.get("anyOf", []) if item.get("type") == "integer"), prop)
            integer["maximum"] = min(integer.get("maximum", 2147483647), 2147483647)
            integer["minimum"] = max(integer.get("minimum", -2147483648), -2147483648)
    nonnegative_fields = {
        "MeasureDefinition": ("default",),
        "FlatCharge": ("amount",),
        "PerUnitCharge": ("rate",),
        "PackageCharge": ("amount",),
        "GraduatedTier": ("rate",),
        "CreditAllowance": ("amount",),
        "QuotaDefinition": ("limit",),
        "DecimalRange": ("minimum", "maximum", "default"),
    }
    positive_fields = {
        "PerUnitCharge": ("unit_size",),
        "PackageCharge": ("units",),
        "GraduatedTier": ("up_to",),
        "PlanDefinition": ("credit_line",),
        "GrantAward": ("amount",),
        "CycleGrant": ("amount",),
        "TopupOffer": ("credits_per_unit",),
        "CreditDisplay": ("units_per_major",),
    }
    stored_credit_fields = {
        "PlanDefinition": ("credit_line",),
        "CreditAllowance": ("amount",),
        "QuotaDefinition": ("limit",),
        "GrantAward": ("amount",),
        "CycleGrant": ("amount",),
        "TopupOffer": ("credits_per_unit",),
        "DecimalRange": ("minimum", "maximum", "default"),
    }
    for positive, definitions in ((False, nonnegative_fields), (True, positive_fields)):
        for definition, fields in definitions.items():
            for field in fields:
                prop = schema["$defs"][definition]["properties"][field]
                string = next(
                    (item for item in prop.get("anyOf", []) if item.get("type") == "string"),
                    prop,
                )
                bounded = field in stored_credit_fields.get(definition, ())
                integer = r"(?:0|[1-9][0-9]{0,13})" if bounded else r"(?:0|[1-9][0-9]*)"
                fraction = r"(?:\.[0-9]{1,6}0*)?" if bounded else r"(?:\.[0-9]+)?"
                # Negative zero is accepted by the runtime's non-negative check.
                string["pattern"] = rf"^(?:-0(?:\.0+)?|{integer}{fraction})$"
                if positive:
                    string["not"] = {"pattern": r"^-?0(?:\.0+)?$"}

    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = "https://zonastery.github.io/bursar/pricing-config.schema.json"
    schema["$comment"] = "Structural schema. Run `bursar config validate` for cross-reference and pricing semantics."
    return schema


def canonical_json_schema() -> dict[str, Any]:
    """Return the canonical catalog schema."""
    return _config_json_schema(_CanonicalJsonSchema)

"""Provider-secret-free product catalog projections."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Any, Literal, NotRequired, TypedDict

from bursar.config.availability import offer_is_available
from bursar.config.parse_commerce import has_provider_binding
from bursar.config.types import BursarConfig, FeatureValue, SubscriptionOffer, TopupOffer


class PublicCatalogWindow(TypedDict):
    type: Literal["calendar", "rolling", "fixed", "plan_assignment"]
    unit: str
    count: int
    timezone: NotRequired[str]


class PublicCatalogPrice(TypedDict):
    amount_minor: int
    currency: str
    tax_behavior: Literal["inclusive", "exclusive", "unspecified"]


class PublicCatalogInterval(TypedDict):
    unit: str
    count: int


class PublicCatalogQuantity(TypedDict):
    minimum: int
    maximum: int
    default: int


class PublicCatalogAvailability(TypedDict):
    starts_at: NotRequired[str]
    ends_at: NotRequired[str]
    regions: list[str]


class PublicCatalogOffer(TypedDict):
    key: str
    type: Literal["subscription", "topup"]
    display_name: str
    description: NotRequired[str]
    sort_order: int
    price: PublicCatalogPrice
    billing_interval: NotRequired[PublicCatalogInterval]
    trial: NotRequired[PublicCatalogInterval]
    availability: NotRequired[PublicCatalogAvailability]
    credits_per_unit: NotRequired[str]
    quantity: NotRequired[PublicCatalogQuantity]


class PublicCatalogAllowance(TypedDict):
    amount: str
    priority: int
    window: PublicCatalogWindow


class PublicCatalogQuota(TypedDict):
    operation: str
    measure: str
    limit: str
    window: PublicCatalogWindow
    enforcement: Literal["block", "allow"]


class PublicCatalogPlan(TypedDict):
    key: str
    display_name: str
    description: NotRequired[str]
    rank: int
    features: dict[str, FeatureValue]
    allowance: NotRequired[PublicCatalogAllowance]
    quotas: dict[str, PublicCatalogQuota]
    offers: list[PublicCatalogOffer]


class PublicCatalogDisplay(TypedDict):
    currency: str
    units_per_major: str


class PublicCatalog(TypedDict):
    version: Literal[1]
    default_plan: str | None
    credit_display: PublicCatalogDisplay | None
    plans: list[PublicCatalogPlan]
    topups: list[PublicCatalogOffer]


def _window(value: Any) -> PublicCatalogWindow:
    if value.type == "calendar":
        return {
            "type": value.type,
            "unit": value.unit,
            "count": value.count,
            "timezone": value.timezone,
        }
    if value.type == "plan_assignment":
        return {
            "type": value.type,
            "unit": value.interval.unit,
            "count": value.interval.count,
            "timezone": value.timezone,
        }
    return {
        "type": value.type,
        "unit": value.duration.unit,
        "count": value.duration.count,
    }


def _offer(key: str, value: SubscriptionOffer | TopupOffer) -> PublicCatalogOffer:
    result: PublicCatalogOffer = {
        "key": key,
        "type": value.type,
        "display_name": value.display_name,
        "sort_order": value.sort_order,
        "price": {
            "amount_minor": value.price.amount_minor,
            "currency": value.price.currency,
            "tax_behavior": value.price.tax_behavior,
        },
    }
    if value.description:
        result["description"] = value.description
    if value.availability is not None:
        availability: PublicCatalogAvailability = {"regions": list(value.availability.regions)}
        if value.availability.starts_at is not None:
            availability["starts_at"] = value.availability.starts_at.isoformat()
        if value.availability.ends_at is not None:
            availability["ends_at"] = value.availability.ends_at.isoformat()
        result["availability"] = availability
    if isinstance(value, SubscriptionOffer):
        if value.trial is not None:
            result["trial"] = {"unit": value.trial.unit, "count": value.trial.count}
        result["billing_interval"] = {
            "unit": value.billing_interval.unit,
            "count": value.billing_interval.count,
        }
    else:
        result["credits_per_unit"] = str(value.credits_per_unit)
        result["quantity"] = {
            "minimum": value.quantity.minimum,
            "maximum": value.quantity.maximum,
            "default": value.quantity.default,
        }
    return result


def project_public_catalog(
    config: BursarConfig,
    *,
    region: str | None = None,
    at: datetime | None = None,
    available_only: bool = False,
    provider_environment: str | None = None,
    providers: set[str] | None = None,
) -> PublicCatalog:
    """Return a JSON-safe catalog without provider product identifiers."""

    if at is not None and (at.tzinfo is None or at.utcoffset() is None):
        raise ValueError("at must be timezone-aware")
    at = at if at is not None else datetime.now(UTC)

    def bound(offer: SubscriptionOffer | TopupOffer) -> bool:
        if provider_environment is None:
            return True
        for name, ref in offer.providers.items():
            if providers is not None and name not in providers:
                continue
            if has_provider_binding(ref, provider_environment):
                return True
        return False

    offer_items = [
        (key, offer)
        for key, offer in config.commerce.offers.items()
        if (not available_only or offer_is_available(offer.availability, region, at)) and bound(offer)
    ]
    plans: list[PublicCatalogPlan] = []
    for key, plan in sorted(config.plans.items(), key=lambda item: (item[1].rank, item[0])):
        plan_offers = [
            _offer(offer_key, offer)
            for offer_key, offer in offer_items
            if isinstance(offer, SubscriptionOffer) and offer.plan == key
        ]
        plan_offers.sort(key=lambda offer: (offer["sort_order"], offer["key"]))
        public_plan: PublicCatalogPlan = {
            "key": key,
            "display_name": plan.display_name,
            "rank": plan.rank,
            "features": {
                **{feature_key: feature.default for feature_key, feature in config.entitlements.features.items()},
                **plan.features,
            },
            "quotas": {
                quota_key: {
                    "operation": quota.operation,
                    "measure": quota.measure,
                    "limit": str(quota.limit),
                    "window": _window(quota.window),
                    "enforcement": quota.enforcement,
                }
                for quota_key, quota in plan.quotas.items()
            },
            "offers": plan_offers,
        }
        if plan.description:
            public_plan["description"] = plan.description
        if plan.credit_allowance:
            public_plan["allowance"] = {
                "amount": str(plan.credit_allowance.amount),
                "priority": plan.credit_allowance.priority,
                "window": _window(plan.credit_allowance.window),
            }
        plans.append(public_plan)
    topups = [_offer(key, offer) for key, offer in offer_items if isinstance(offer, TopupOffer)]
    topups.sort(key=lambda offer: (offer["sort_order"], offer["key"]))
    return {
        "version": 1,
        "default_plan": config.catalog.default_plan,
        "credit_display": (
            {
                "currency": config.credits.display.currency,
                "units_per_major": str(config.credits.display.units_per_major),
            }
            if config.credits.display
            else None
        ),
        "plans": plans,
        "topups": topups,
    }


def _decimal_string(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def project_public_operation_costs(config: BursarConfig) -> dict[str, dict[str, str | None]]:
    """Return fixed prices for exposed operations by plan and public alias.

    Denied operations and prices requiring usage inputs return None.
    """
    from bursar.engine import PricingEngine
    from bursar.metrics import UsageMetrics

    engine = PricingEngine(config)
    pricing = config.pricing
    result: dict[str, dict[str, str | None]] = {}
    for plan_key, plan in config.plans.items():
        costs: dict[str, str | None] = {}
        result[plan_key] = costs
        if pricing is None:
            continue
        for source, operation in pricing.operations.items():
            if not operation.expose:
                continue
            name = source if operation.expose is True else operation.expose
            costs[name] = None
            if plan.allowed_operations != "all" and (
                plan.allowed_operations == "none" or source not in plan.allowed_operations
            ):
                continue
            card = engine._resolve_rate_card(pricing, plan.rate_card)
            price = pricing.operation_pricing(card, source)
            if (
                price is None
                or price.charge is None
                or price.charge.type != "flat"
                or price.rules
                or any(dimension.required for dimension in operation.dimensions.values())
                or any(measure.default is None for measure in operation.measures.values())
            ):
                continue
            measures = {
                key: measure.default for key, measure in operation.measures.items() if measure.default is not None
            }
            total = engine.calculate(UsageMetrics(operation=source, measures=measures), rate_card=plan.rate_card).total
            costs[name] = _decimal_string(total)
    return result


class PublicAutoRechargeTerms(TypedDict):
    topup_key: str
    quantity: int
    credits: str
    amount_minor: int
    currency: str
    tax_behavior: Literal["inclusive", "exclusive", "unspecified"]
    threshold_credits: str
    max_purchases: int
    limit_window: PublicCatalogWindow
    cooldown: dict[str, str | int]
    max_consecutive_failures: int


def project_public_auto_recharge_terms(
    config: BursarConfig,
    *,
    provider_environment: str,
    providers: set[str] | None = None,
    region: str | None = None,
    at: datetime | None = None,
) -> PublicAutoRechargeTerms | None:
    """Return available default enrollment terms without provider identifiers."""
    recharge = config.commerce.auto_recharge
    if recharge is None or not recharge.eligible_topups:
        return None
    key = recharge.eligible_topups[0]
    catalog = project_public_catalog(
        config,
        region=region,
        at=at,
        available_only=True,
        provider_environment=provider_environment,
        providers=providers,
    )
    offer = next((item for item in catalog["topups"] if item["key"] == key), None)
    if offer is None or "credits_per_unit" not in offer:
        return None
    quantity = recharge.quantity.default
    amount = offer["price"]["amount_minor"] * quantity
    if amount > 9007199254740991 or amount < 0:
        return None
    with localcontext() as context:
        context.prec = 50
        credits = _decimal_string(Decimal(offer["credits_per_unit"]) * quantity)
    return {
        "topup_key": key,
        "quantity": quantity,
        "credits": credits,
        "amount_minor": amount,
        "currency": offer["price"]["currency"],
        "tax_behavior": offer["price"]["tax_behavior"],
        "threshold_credits": _decimal_string(recharge.balance_below.default),
        "max_purchases": recharge.limits.max_purchases,
        "limit_window": _window(recharge.limits.window),
        "cooldown": {"unit": recharge.limits.cooldown.unit, "count": recharge.limits.cooldown.count},
        "max_consecutive_failures": recharge.limits.max_consecutive_failures,
    }

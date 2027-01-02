"""Bursar configuration validation and loading — mirrors JS SDK ``config.ts``."""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, localcontext
from typing import Any

from pydantic import ValidationError

from bursar.config.parse_access import _validate_entitlements
from bursar.config.parse_commerce import _validate_commerce
from bursar.config.parse_credits import _validate_credits
from bursar.config.parse_plans import _validate_plan
from bursar.config.parse_pricing import _validate_pricing
from bursar.config.types import (
    AutoRechargeGuardrails,
    BooleanFeature,
    BursarConfig,
    Charge,
    CommerceConfig,
    ConfigError,
    CreditsConfig,
    CustomObjectReference,
    DodoProductReference,
    EqualMatcher,
    ExpressionCharge,
    FeatureDefinition,
    FlatCharge,
    GraduatedCharge,
    InMatcher,
    IntegerFeature,
    NotInMatcher,
    OperationPricing,
    PackageCharge,
    PaddlePriceReference,
    PerUnitCharge,
    PlanDefinition,
    PlanEvolution,
    PlanRolloutStrategy,
    PrefixMatcher,
    PriceRule,
    PricingConfig,
    ProviderId,
    RangeMatcher,
    StringFeature,
    StripePriceReference,
    SubscriptionChangePolicy,
    SubscriptionChanges,
    SubscriptionEndExpiry,
    SubscriptionOffer,
    SumCharge,
    TopupOffer,
    VolumeCharge,
    Window,
    _validate_map_keys,
)
from bursar.shared.numbers import MAX_SAFE_INTEGER

BursarConfigData = BursarConfig | dict[str, Any]
ParsedBursarConfig = BursarConfig


def _subscription_plans(commerce: CommerceConfig) -> set[str]:
    return {offer.plan for offer in commerce.offers.values() if isinstance(offer, SubscriptionOffer)}


def validate_catalog_rollout(
    config: BursarConfig | None,
    rollout: Mapping[str, PlanRolloutStrategy] | None,
) -> dict[str, PlanRolloutStrategy]:
    result: dict[str, PlanRolloutStrategy] = dict(rollout or {})
    for plan_key, strategy in result.items():
        if config is not None and plan_key not in config.plans:
            raise ConfigError(f"rollout references unknown plan '{plan_key}'")
        if strategy not in ("immediate", "next_renewal", "new_assignments_only"):
            raise ConfigError(f"rollout.{plan_key} has unknown strategy '{strategy}'")
    return result


def _validate_feature_value(
    plan_key: str,
    feature_key: str,
    value: bool | int | str,
    definition: FeatureDefinition,
) -> None:
    path = f"plans.{plan_key}.features.{feature_key}"
    if isinstance(definition, BooleanFeature):
        if type(value) is not bool:
            raise ValueError(f"{path} must be boolean")
        return
    if isinstance(definition, IntegerFeature):
        if type(value) is not int:
            raise ValueError(f"{path} must be integer")
        if definition.expose and value < 0:
            raise ValueError(f"{path} capacity must be nonnegative")
        if definition.minimum is not None and value < definition.minimum:
            raise ValueError(f"{path} is below the feature minimum")
        if definition.maximum is not None and value > definition.maximum:
            raise ValueError(f"{path} exceeds the feature maximum")
        return
    if isinstance(definition, StringFeature):
        if not isinstance(value, str):
            raise ValueError(f"{path} must be string")
        if definition.pattern is not None and re.search(definition.pattern, value) is None:
            raise ValueError(f"{path} does not match the feature pattern")
        return
    if value not in definition.values:
        raise ValueError(f"{path}: '{value}' must be one of {definition.values}")


def _validate_plan_pricing(config: BursarConfig, plan_key: str, plan: PlanDefinition) -> None:
    pricing = config.pricing
    if plan.concurrency is not None:
        _validate_map_keys(plan.concurrency.operations, f"plans.{plan_key}.concurrency.operations")
        for operation in plan.concurrency.operations:
            if pricing is None or operation not in pricing.operations:
                raise ValueError(f"plans.{plan_key}.concurrency.operations references unknown operation '{operation}'")
    if plan.rate_card is not None and (pricing is None or plan.rate_card not in pricing.rate_cards):
        raise ValueError(f"plans.{plan_key}.rate_card references unknown rate card '{plan.rate_card}'")
    access = plan.allowed_operations
    if access == "none":
        return
    if pricing is None:
        raise ValueError(f"plans.{plan_key}.allowed_operations requires pricing")
    operations = pricing.operations.keys() if access == "all" else access
    for operation in operations:
        if operation not in pricing.operations:
            raise ValueError(f"plans.{plan_key} references unknown operation '{operation}'")
        if plan.rate_card is None or not pricing.resolves_operation(plan.rate_card, operation):
            raise ValueError(f"plans.{plan_key} enables operation '{operation}' without pricing in its rate card")


def _validate_plan_entitlements(config: BursarConfig, plan_key: str, plan: PlanDefinition) -> None:
    for feature_key, value in plan.features.items():
        definition = config.entitlements.features.get(feature_key)
        if definition is None:
            raise ValueError(f"plans.{plan_key}.features.{feature_key} references unknown feature '{feature_key}'")
        _validate_feature_value(plan_key, feature_key, value, definition)
    for quota_key, quota in plan.quotas.items():
        if config.pricing is None or quota.operation not in config.pricing.operations:
            raise ValueError(f"plans.{plan_key}.quotas.{quota_key} references unknown operation '{quota.operation}'")
        measures = config.pricing.operations[quota.operation].measures
        if quota.measure not in measures:
            raise ValueError(f"plans.{plan_key}.quotas.{quota_key} references unknown measure '{quota.measure}'")


def _validate_plan_allowance(config: BursarConfig, plan_key: str, plan: PlanDefinition) -> None:
    if plan.credit_allowance is not None and config.credits.default_bucket is None:
        raise ValueError(f"plans.{plan_key}.credit_allowance requires credits.default_bucket")


def _validate_configured_plan(
    config: BursarConfig,
    plan_key: str,
    plan: PlanDefinition,
    subscription_plans: set[str],
) -> None:
    _validate_plan(plan)
    if plan.evolution is None:
        plan.evolution = PlanEvolution(
            default_rollout="next_renewal" if plan_key in subscription_plans else "immediate"
        )
    _validate_plan_pricing(config, plan_key, plan)
    _validate_plan_entitlements(config, plan_key, plan)
    _validate_plan_allowance(config, plan_key, plan)


def _validate_grant_programs(config: BursarConfig) -> None:
    for program_key, program in config.credits.grant_programs.items():
        unknown_plans = set(program.eligibility.plans).difference(config.plans)
        if unknown_plans:
            raise ValueError(
                f"credits.grant_programs.{program_key}.eligibility references unknown plans {sorted(unknown_plans)}"
            )


def _validate_paddle_changes(commerce: CommerceConfig) -> None:
    provider_key = next((key for key, provider in commerce.providers.items() if provider.type == "paddle"), None)
    if provider_key is None or commerce.subscription_changes is None:
        return
    for policy_key in ("upgrade", "downgrade", "lateral", "cadence_change"):
        policy = getattr(commerce.subscription_changes, policy_key)
        if policy is not None and policy.effective == "renewal":
            raise ValueError(
                f"commerce.subscription_changes.{policy_key} cannot use effective: renewal with "
                f"Paddle provider '{provider_key}'; use effective: immediate"
            )


def _validate_commerce_offers(config: BursarConfig) -> None:
    for offer_key, offer in config.commerce.offers.items():
        if isinstance(offer, SubscriptionOffer):
            if offer.trial is not None:
                provider_types = {config.commerce.providers[key].type for key in offer.providers}
                if provider_types & {"stripe", "dodo", "paddle"}:
                    if offer.trial.unit not in {"day", "week"}:
                        raise ValueError(
                            f"commerce.offers.{offer_key}.trial requires day or week units for Stripe, Dodo and Paddle"
                        )
                    days = offer.trial.count * (7 if offer.trial.unit == "week" else 1)
                    if (
                        days < 1
                        or ("stripe" in provider_types and days > 730)
                        or ("dodo" in provider_types and days > 10000)
                    ):
                        raise ValueError(f"commerce.offers.{offer_key}.trial is outside the supported provider range")
            if offer.plan not in config.plans:
                raise ValueError(f"commerce.offers.{offer_key}.plan references unknown plan '{offer.plan}'")
            if offer.cycle_grant is not None and offer.cycle_grant.bucket not in config.credits.buckets:
                raise ValueError(f"commerce.offers.{offer_key}.cycle_grant references unknown bucket")
        else:
            if offer.price.amount_minor <= 0:
                raise ValueError(f"commerce.offers.{offer_key}.price.amount_minor must be positive for a top-up")
            if offer.bucket not in config.credits.buckets:
                raise ValueError(f"commerce.offers.{offer_key}.bucket references unknown bucket")
            if isinstance(offer.expiry, SubscriptionEndExpiry):
                raise ValueError(f"commerce.offers.{offer_key} top-up cannot use subscription_end expiry")
            if offer.price.amount_minor * offer.quantity.maximum > MAX_SAFE_INTEGER:
                raise ValueError(f"commerce.offers.{offer_key} maximum charge exceeds safe integer")
            # Multiplication must remain exact even at the upper storage boundary.
            with localcontext() as ctx:
                ctx.prec = 64
                if offer.credits_per_unit * offer.quantity.maximum >= Decimal("100000000000000"):
                    raise ValueError(f"commerce.offers.{offer_key} maximum credits exceed stored credit range")


def _validate_auto_recharge(config: BursarConfig) -> None:
    auto = config.commerce.auto_recharge
    if auto is None:
        return
    cooldown = auto.limits.cooldown
    seconds_per_unit = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
    if cooldown.count * seconds_per_unit[cooldown.unit] > 2147483647:
        raise ValueError("commerce.auto_recharge.limits.cooldown exceeds the stored seconds range")
    currencies: set[str] = set()
    for topup_key in auto.eligible_topups:
        offer = config.commerce.offers.get(topup_key)
        if not isinstance(offer, TopupOffer):
            raise ValueError(f"commerce.auto_recharge references non-top-up offer '{topup_key}'")
        currencies.add(offer.price.currency)
        if auto.quantity.minimum < offer.quantity.minimum or auto.quantity.maximum > offer.quantity.maximum:
            raise ValueError(f"commerce.auto_recharge.quantity must fit commerce.offers.{topup_key}.quantity")
        if offer.price.amount_minor * auto.quantity.maximum > MAX_SAFE_INTEGER:
            raise ValueError(f"commerce.auto_recharge maximum charge exceeds safe integer for '{topup_key}'")
    if len(currencies) != 1:
        raise ValueError("commerce.auto_recharge eligible top-ups must use one currency")


def validate_bursar_config(config: BursarConfig) -> BursarConfig:
    if config.pricing is not None:
        _validate_pricing(config.pricing)
    _validate_credits(config.credits)
    _validate_entitlements(config.entitlements)
    _validate_commerce(config.commerce)
    _validate_paddle_changes(config.commerce)
    _validate_map_keys(config.plans, "plans")
    if config.plans and config.catalog.default_plan is None:
        raise ValueError("catalog.default_plan is required when plans are configured")
    if config.catalog.default_plan is not None and config.catalog.default_plan not in config.plans:
        raise ValueError(f"catalog.default_plan references unknown plan '{config.catalog.default_plan}'")
    if config.catalog.subscription_end_plan is not None and config.catalog.subscription_end_plan not in config.plans:
        raise ValueError(
            f"catalog.subscription_end_plan references unknown plan '{config.catalog.subscription_end_plan}'"
        )
    subscription_plans = _subscription_plans(config.commerce)
    for plan_key, plan in config.plans.items():
        _validate_configured_plan(config, plan_key, plan, subscription_plans)
    _validate_grant_programs(config)
    _validate_commerce_offers(config)
    _validate_auto_recharge(config)
    return config


def _inline_priced_operations(data: dict[str, Any]) -> set[str]:
    """Name the operations whose price moves to the standard rate card, so errors can show the author's path."""
    node: Any = data.get("pricing")
    pricing = node if isinstance(node, dict) else {}
    operations = pricing.get("operations")
    if not isinstance(operations, dict):
        return set()
    explicit: Any = pricing.get("rate_cards")
    for key in ("standard", "operations"):
        explicit = explicit.get(key) if isinstance(explicit, dict) else None
    explicit = explicit if isinstance(explicit, dict) else {}
    return {
        name
        for name, operation in operations.items()
        if isinstance(name, str)
        and isinstance(operation, dict)
        and {"charge", "rules"} & operation.keys()
        and name not in explicit
    }


def load_config_from_dict(data: dict[str, Any], environment: str | None = None) -> BursarConfig:
    from bursar.config.authoring import normalize_config

    inline_prices = _inline_priced_operations(data)
    try:
        return validate_bursar_config(BursarConfig.model_validate(normalize_config(data, environment)))
    except ConfigError:
        raise
    except ValidationError as exc:
        raise ConfigError(validation_error=exc, inline_price_operations=inline_prices) from exc
    except ValueError as exc:
        raise ConfigError(str(exc), inline_price_operations=inline_prices) from exc


def resolve_provider_id(value: ProviderId, environment: str | None) -> str:
    """Resolve a provider ID only for the selected financial namespace."""
    if isinstance(value, str):
        return value
    if environment not in ("test", "live", "sandbox") or environment not in value:
        raise ConfigError(f"provider ID has no binding for environment {environment or '<unspecified>'}")
    return value[environment]


def canonical_bursar_config_dict(data: BursarConfigData, environment: str | None = None) -> dict[str, Any]:
    raw = data.model_dump(mode="json", exclude_unset=True) if isinstance(data, BursarConfig) else data
    return canonical_parsed_bursar_config_dict(load_config_from_dict(raw, environment))


def canonical_parsed_bursar_config_dict(
    data: ParsedBursarConfig,
) -> dict[str, Any]:
    """Serialize an already parsed config without re-validating it."""
    return data.model_dump(mode="json", exclude_none=True)


__all__ = [
    "AutoRechargeGuardrails",
    "BursarConfig",
    "BursarConfigData",
    "canonical_bursar_config_dict",
    "canonical_parsed_bursar_config_dict",
    "Charge",
    "CommerceConfig",
    "ConfigError",
    "CreditsConfig",
    "CustomObjectReference",
    "DodoProductReference",
    "EqualMatcher",
    "ExpressionCharge",
    "FeatureDefinition",
    "FlatCharge",
    "GraduatedCharge",
    "InMatcher",
    "load_config_from_dict",
    "NotInMatcher",
    "OperationPricing",
    "PackageCharge",
    "PerUnitCharge",
    "ParsedBursarConfig",
    "PlanDefinition",
    "PlanEvolution",
    "PlanRolloutStrategy",
    "PrefixMatcher",
    "PriceRule",
    "PricingConfig",
    "RangeMatcher",
    "PaddlePriceReference",
    "StripePriceReference",
    "SubscriptionEndExpiry",
    "SubscriptionChangePolicy",
    "SubscriptionChanges",
    "SubscriptionOffer",
    "SumCharge",
    "TopupOffer",
    "validate_bursar_config",
    "validate_catalog_rollout",
    "VolumeCharge",
    "Window",
    "_validate_map_keys",
]

"""Typed operation pricing engine for the Bursar version-1 catalog."""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Context, Decimal, localcontext
from typing import Any

from bursar.breakdown import CostBreakdown
from bursar.config import (
    BursarConfig,
    Charge,
    ConfigError,
    EqualMatcher,
    ExpressionCharge,
    FlatCharge,
    GraduatedCharge,
    InMatcher,
    NotInMatcher,
    PackageCharge,
    PerUnitCharge,
    PrefixMatcher,
    PriceRule,
    PricingConfig,
    RangeMatcher,
    SumCharge,
    VolumeCharge,
    load_config_from_dict,
)
from bursar.config.types import _canonical_decimal
from bursar.expr import evaluate_expression, quantize_money
from bursar.metrics import UsageMetrics

__all__ = ["PricingEngine"]


class PricingEngine:
    """Calculate exact credit costs from typed catalog charge rules."""

    def __init__(self, config: BursarConfig) -> None:
        self._config = config

    def _fixed_operation_metrics(self, plan_key: str, source: str) -> UsageMetrics | None:
        """Return default metrics only when the assigned plan has a fixed operation price."""
        plan = self._config.plans.get(plan_key)
        if plan is None:
            raise ConfigError(f"Unknown plan '{plan_key}' in assigned catalog")
        pricing = self._config.pricing
        if pricing is None or source not in pricing.operations:
            return None
        if plan.allowed_operations != "all" and (
            plan.allowed_operations == "none" or source not in plan.allowed_operations
        ):
            return None
        operation = pricing.operations[source]
        card = self._resolve_rate_card(pricing, plan.rate_card)
        price = pricing.operation_pricing(card, source)
        if (
            price is None
            or price.charge is None
            or price.charge.type != "flat"
            or price.rules
            or any(dimension.required for dimension in operation.dimensions.values())
            or any(measure.default is None for measure in operation.measures.values())
        ):
            return None
        return UsageMetrics(
            operation=source,
            measures={
                key: measure.default for key, measure in operation.measures.items() if measure.default is not None
            },
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any], environment: str | None = None) -> PricingEngine:
        return cls(load_config_from_dict(data, environment))

    @property
    def pricing_schema(self) -> dict[str, Any]:
        return self._config.model_dump(mode="json", exclude_none=True)

    def calculate(self, metrics: UsageMetrics, *, rate_card: str | None = None) -> CostBreakdown:
        pricing = self._config.pricing
        if pricing is None:
            raise ConfigError("usage pricing not configured")
        operation_name = metrics.operation
        measures = self._validate_usage(pricing, metrics)
        card_key = self._resolve_rate_card(pricing, rate_card)
        operation_price = pricing.operation_pricing(card_key, operation_name)
        if operation_price is None:
            raise ConfigError(f"rate card '{card_key}' has no price for operation '{operation_name}'")
        rule = next(
            (candidate for candidate in operation_price.rules if self._matches(candidate, metrics.dimensions)),
            None,
        )
        if rule is not None:
            charge = rule.charge
        elif operation_price.charge is not None:
            charge = operation_price.charge
        else:
            raise ConfigError(f"no price rule matched operation '{operation_name}' in rate card '{card_key}'")

        with localcontext(Context(prec=50, rounding=ROUND_HALF_UP)):
            value = self._evaluate_charge(charge, measures)
            if not value.is_finite() or value < 0:
                raise ConfigError(f"price charge for '{operation_name}' produced a negative or non-finite credit cost")
            total = quantize_money(value)
        return CostBreakdown(
            model_credits=Decimal(0),
            tool_credits=Decimal(0),
            search_credits=Decimal(0),
            cache_savings=Decimal(0),
            fixed_credits=Decimal(0),
            operation_credits=total,
            total=total,
            breakdown={
                "operation": operation_name,
                "rate_card": card_key,
                "charge_type": charge.type,
                "measures": {key: _canonical_decimal(value) for key, value in measures.items()},
                "dimensions": metrics.dimensions,
            },
        )

    def calculate_batch(self, metrics: list[UsageMetrics], *, rate_card: str | None = None) -> list[CostBreakdown]:
        return [self.calculate(item, rate_card=rate_card) for item in metrics]

    def get_rate_card_for_plan(self, plan_id: str | None) -> str | None:
        if not plan_id:
            return None
        plan = self._config.plans.get(plan_id)
        return None if plan is None else plan.rate_card

    @staticmethod
    def _validate_usage(pricing: PricingConfig, metrics: UsageMetrics) -> dict[str, Decimal]:
        """Check declared inputs and fill omitted measures from their defaults."""
        operation_name = metrics.operation
        definition = pricing.operations.get(operation_name)
        if definition is None:
            raise ConfigError(f"unknown usage operation '{operation_name}'")

        for name, dimension in definition.dimensions.items():
            value = metrics.dimensions.get(name)
            if value is None:
                if dimension.required:
                    raise ConfigError(f"operation '{operation_name}' requires dimension '{name}'")
                continue
            if dimension.type == "string" and not isinstance(value, str):
                raise ConfigError(f"dimension '{name}' must be string")
            if dimension.type == "number" and not isinstance(value, Decimal):
                raise ConfigError(f"dimension '{name}' must be numeric")
            if dimension.type == "boolean" and type(value) is not bool:
                raise ConfigError(f"dimension '{name}' must be boolean")

        for name, measure in definition.measures.items():
            if measure.default is None and name not in metrics.measures:
                raise ConfigError(f"operation '{operation_name}' requires usage measure '{name}'")

        completed = dict(metrics.measures)
        for name, measure in definition.measures.items():
            if name not in completed and measure.default is not None:
                completed[name] = measure.default
        return completed

    @staticmethod
    def _resolve_rate_card(pricing: PricingConfig, requested: str | None) -> str:
        cards = pricing.rate_cards
        if requested is not None:
            if requested not in cards:
                raise ConfigError(f"unknown rate card '{requested}'")
            return requested
        if "standard" in cards:
            return "standard"
        if len(cards) == 1:
            return next(iter(cards))
        raise ConfigError("rate_card is required when more than one rate card is configured")

    @staticmethod
    def _matches(rule: PriceRule, dimensions: dict[str, str | Decimal | bool]) -> bool:
        for name, matcher in rule.when.items():
            if name not in dimensions:
                return False
            value = dimensions[name]
            if isinstance(matcher, EqualMatcher) and value != matcher.value:
                return False
            if isinstance(matcher, InMatcher) and value not in matcher.values:
                return False
            if isinstance(matcher, NotInMatcher) and value in matcher.values:
                return False
            if isinstance(matcher, PrefixMatcher) and (
                not isinstance(value, str) or not value.startswith(matcher.value)
            ):
                return False
            if isinstance(matcher, RangeMatcher):
                if not isinstance(value, Decimal):
                    return False
                if matcher.gt is not None and value <= matcher.gt:
                    return False
                if matcher.gte is not None and value < matcher.gte:
                    return False
                if matcher.lt is not None and value >= matcher.lt:
                    return False
                if matcher.lte is not None and value > matcher.lte:
                    return False
        return True

    def _evaluate_charge(self, charge: Charge, measures: dict[str, Decimal]) -> Decimal:
        if isinstance(charge, FlatCharge):
            return charge.amount
        if isinstance(charge, PerUnitCharge):
            return measures[charge.measure] * charge.rate / charge.unit_size
        if isinstance(charge, PackageCharge):
            packages = measures[charge.measure] / charge.units
            rounding = {
                "ceil": ROUND_CEILING,
                "floor": ROUND_FLOOR,
                "nearest": ROUND_HALF_UP,
            }[charge.rounding]
            return packages.to_integral_value(rounding=rounding) * charge.amount
        if isinstance(charge, GraduatedCharge):
            remaining = measures[charge.measure]
            previous = Decimal(0)
            total = Decimal(0)
            for tier in charge.tiers:
                units = remaining if tier.up_to is None else min(remaining, tier.up_to - previous)
                if units > 0:
                    total += units * tier.rate
                    remaining -= units
                if remaining <= 0:
                    break
                previous = tier.up_to if tier.up_to is not None else previous
            return total
        if isinstance(charge, VolumeCharge):
            value = measures[charge.measure]
            tier = next(
                (candidate for candidate in charge.tiers if candidate.up_to is None or value <= candidate.up_to),
                charge.tiers[-1],
            )
            return value * tier.rate
        if isinstance(charge, ExpressionCharge):
            return evaluate_expression(charge.formula, measures)
        if isinstance(charge, SumCharge):
            return sum(
                (self._evaluate_charge(component, measures) for component in charge.components),
                start=Decimal(0),
            )
        raise AssertionError(f"unsupported charge type: {type(charge).__name__}")

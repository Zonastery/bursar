"""Catalog-driven advisory entitlement previews."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any, Literal

from bursar.config.types import BooleanFeature, CapacityExposure, IntegerFeature
from bursar.credits.service import CreditsService, _canonical_decimal
from bursar.credits.service_types import CanAffordRequest
from bursar.credits.types import CanAffordResult, GetUserPlanResult, QuotaState
from bursar.engine import PricingEngine
from bursar.errors import ConfigError
from bursar.metrics import UsageMetrics


@dataclass(frozen=True)
class _Exposure:
    name: str
    kind: Literal["operation", "boolean", "capacity"]
    source: str


@dataclass(frozen=True)
class _Operation:
    name: str
    source: str
    metrics: UsageMetrics | None


def _exposures(engine: PricingEngine, only: str | None) -> list[_Exposure]:
    config = engine._config
    items: list[_Exposure] = []
    if config.pricing:
        for source, operation in config.pricing.operations.items():
            if operation.expose:
                items.append(_Exposure(source if operation.expose is True else operation.expose, "operation", source))
    for source, feature in config.entitlements.features.items():
        if isinstance(feature, BooleanFeature) and feature.expose:
            items.append(_Exposure(source if feature.expose is True else feature.expose, "boolean", source))
        elif isinstance(feature, IntegerFeature) and isinstance(feature.expose, CapacityExposure):
            items.append(_Exposure(feature.expose.name, "capacity", source))
    if only is not None:
        items = [item for item in items if item.name == only]
        if not items:
            raise ConfigError(f"Unknown public entitlement '{only}'")
    return items


def _feature_access(
    item: _Exposure,
    plan: GetUserPlanResult,
    assigned: PricingEngine,
    user_id: str,
    counters: Mapping[str, Callable[[str], int]],
) -> dict[str, Any]:
    feature = assigned._config.entitlements.features.get(item.source)
    value = plan.entitlements.get(item.source)
    if item.kind == "boolean":
        allowed = isinstance(feature, BooleanFeature) and value is not None and value.value is True
        return {"allowed": allowed, "reason": None if allowed else "not_entitled"}
    if not isinstance(feature, IntegerFeature):
        return {
            "allowed": False,
            "reason": "capacity_exceeded",
            "current": 0,
            "limit": 0,
            "remaining": 0,
            "resets_at": None,
        }
    if item.source not in counters:
        raise ConfigError(f"Missing capacity counter '{item.source}'")
    current = counters[item.source](user_id)
    if type(current) is not int or current < 0 or current > 9007199254740991:
        raise ValueError("current must be a nonnegative safe integer")
    limit = (
        value.value if value is not None and type(value.value) is int and 0 <= value.value <= 9007199254740991 else 0
    )
    remaining = max(0, limit - current)
    return {
        "allowed": remaining > 0,
        "reason": None if remaining else "capacity_exceeded",
        "current": current,
        "limit": limit,
        "remaining": remaining,
        "resets_at": None,
    }


def _operation_access(
    operation: _Operation, row: CanAffordResult, quotas: list[QuotaState]
) -> tuple[dict[str, Any], _Repeated]:
    reason = row.reason
    if reason in ("feature_not_entitled", "operation_not_allowed"):
        reason = "not_entitled"
    if reason not in (None, "not_entitled", "quota_exceeded", "insufficient_credits", "concurrency_limit"):
        raise ConfigError(f"Invalid entitlement descriptor '{operation.name}': {reason}")
    measures = operation.metrics.measures if operation.metrics else {}
    candidates = [
        (q, Decimal(measures.get(q.measure, 1)))
        for q in quotas
        if q.operation == operation.source and q.enforcement == "block"
    ]
    candidates = [(q, units) for q, units in candidates if units > 0]
    with localcontext() as context:
        context.prec = 50
        candidates.sort(key=lambda pair: pair[0].remaining / pair[1])
    quota, units = candidates[0] if candidates else (None, Decimal(1))
    access = {
        "allowed": row.affordable,
        "reason": reason,
        "cost": _canonical_decimal(row.cost) if row.cost is not None else None,
        "limit": _canonical_decimal(quota.limit) if quota else None,
        "remaining": _canonical_decimal(quota.remaining) if quota else None,
        "resets_at": quota.window_end if quota else None,
    }
    return access, (reason, quota.remaining if quota else None, units, row.cost)


_Repeated = tuple[str | None, Decimal | None, Decimal, Decimal | None]


class EntitlementService:
    """Advisory previews. Admission and resource limits remain transactional."""

    def __init__(self, credits: CreditsService) -> None:
        self._credits = credits

    def _evaluate(
        self,
        user_id: str,
        counters: Mapping[str, Callable[[str], int]],
        only: str | None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        def preview() -> tuple[dict[str, Any], dict[str, Any]]:
            plan, assigned, version = self._credits._pricing_snapshot(user_id)
            if not plan.plan_key:
                raise ConfigError("Effective billing plan is unavailable")
            if plan.plan_key not in assigned._config.plans:
                raise ConfigError("Assigned catalog plan is unavailable")
            exposures = _exposures(self._credits.catalog._snapshot()[0], only)
            features: dict[str, Any] = {}
            repeated: dict[str, _Repeated] = {}
            operations: list[_Operation] = []
            for item in exposures:
                if item.kind != "operation":
                    features[item.name] = _feature_access(item, plan, assigned, user_id, counters)
                elif assigned._config.pricing is None or item.source not in assigned._config.pricing.operations:
                    features[item.name] = {
                        "allowed": False,
                        "reason": "not_entitled",
                        "cost": None,
                        "remaining": None,
                        "limit": None,
                        "resets_at": None,
                    }
                    repeated[item.name] = ("not_entitled", None, Decimal(1), None)
                else:
                    operations.append(
                        _Operation(
                            item.name, item.source, assigned._fixed_operation_metrics(plan.plan_key, item.source)
                        )
                    )
            requests = [CanAffordRequest(estimate=item.metrics, operation_type=item.source) for item in operations]
            if not requests:
                requests = [CanAffordRequest(estimate=Decimal(0), operation_type="usage")]
            rows: list[CanAffordResult] = []
            for start in range(0, len(requests), 100):
                rows.extend(
                    self._credits._preview_for_plan(user_id, requests[start : start + 100], plan, assigned, version)
                )
            quotas = self._credits.get_quota_state(user_id) if operations else []
            for item, row in zip(operations, rows, strict=False):
                features[item.name], repeated[item.name] = _operation_access(item, row, quotas)
            available = rows[0].spendable
            return {
                "plan": plan.plan_key,
                "credits": {"available": _canonical_decimal(available)},
                "features": features,
            }, {
                "available": available,
                "operations": repeated,
            }

        return self._credits._with_fresh_quote(preview)

    def snapshot(
        self,
        user_id: str,
        *,
        counters: Mapping[str, Callable[[str], int]] | None = None,
    ) -> dict[str, Any]:
        return self._evaluate(user_id, counters or {}, None)[0]

    def check(
        self,
        user_id: str,
        name: str,
        *,
        counters: Mapping[str, Callable[[str], int]] | None = None,
    ) -> dict[str, Any]:
        return self._evaluate(user_id, counters or {}, name)[0]["features"][name]

    def repeated_use(self, user_id: str, name: str) -> Callable[[int], str | None]:
        _, preview = self._evaluate(user_id, {}, name)
        if name not in preview["operations"]:
            raise ConfigError(f"Expected an operation for '{name}'")
        reason, remaining, units, cost = preview["operations"][name]
        available = preview["available"]

        def reason_at(offset: int) -> str | None:
            if type(offset) is not int or offset < 0 or offset > 9007199254740991:
                raise ValueError("offset must be a nonnegative safe integer")
            if reason in ("not_entitled", "quota_exceeded", "concurrency_limit"):
                return reason
            with localcontext() as context:
                context.prec = 50
                if remaining is not None and remaining < units * (offset + 1):
                    return "quota_exceeded"
                if reason == "insufficient_credits" or (
                    cost is not None and cost > 0 and available < cost * (offset + 1)
                ):
                    return "insufficient_credits"
            return None

        return reason_at

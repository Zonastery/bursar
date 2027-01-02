"""Catalog-driven advisory entitlement previews."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal, localcontext
from typing import Any, Literal

from bursar.config.types import BooleanFeature, CapacityExposure, IntegerFeature
from bursar.credits.service import CreditsService
from bursar.errors import ConfigError, StoreError
from bursar.metrics import UsageMetrics


def _text(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


class EntitlementService:
    """Advisory previews. Admission and resource limits remain transactional."""

    def __init__(self, credits: CreditsService) -> None:
        self._credits = credits

    def _evaluate(  # noqa: C901
        self,
        user_id: str,
        exposure_catalog: Literal["assigned", "active"],
        counters: Mapping[str, Callable[[str], int]],
        only: str | None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if exposure_catalog not in ("assigned", "active"):
            raise ValueError("exposure_catalog must be assigned or active")

        def preview() -> tuple[dict[str, Any], dict[str, Any]]:  # noqa: C901
            plan, assigned, version = self._credits._pricing_snapshot(user_id)
            if not plan.plan_key:
                raise ConfigError("Effective billing plan is unavailable")
            active = self._credits.catalog._snapshot()[0] if exposure_catalog == "active" else assigned
            source_config = active._config
            assigned_config = assigned._config
            plan_definition = assigned_config.plans.get(plan.plan_key)
            if plan_definition is None:
                raise ConfigError("Assigned catalog plan is unavailable")
            exposures: list[tuple[str, str, str]] = []
            if source_config.pricing:
                for source, operation in source_config.pricing.operations.items():
                    if operation.expose:
                        exposures.append(
                            (source if operation.expose is True else operation.expose, "operation", source)
                        )
            for source, feature in source_config.entitlements.features.items():
                if isinstance(feature, BooleanFeature) and feature.expose:
                    exposures.append((source if feature.expose is True else feature.expose, "boolean", source))
                elif isinstance(feature, IntegerFeature) and isinstance(feature.expose, CapacityExposure):
                    exposures.append((feature.expose.name, "capacity", source))
            if only is not None:
                exposures = [item for item in exposures if item[0] == only]
                if not exposures:
                    raise ConfigError(f"Unknown public entitlement '{only}'")
            features: dict[str, Any] = {}
            operations: list[tuple[str, str, Decimal | None, dict[str, str]]] = []
            for name, kind, source in exposures:
                if kind == "operation":
                    pricing = assigned_config.pricing
                    if pricing is None or source not in pricing.operations:
                        features[name] = {
                            "allowed": False,
                            "reason": "not_entitled",
                            "cost": None,
                            "remaining": None,
                            "limit": None,
                            "resets_at": None,
                        }
                        continue
                    op = pricing.operations[source]
                    allowed = plan_definition.allowed_operations == "all" or (
                        plan_definition.allowed_operations != "none" and source in plan_definition.allowed_operations
                    )
                    measures = {key: value.default for key, value in op.measures.items()}
                    metrics = None
                    if allowed:
                        card = assigned._resolve_rate_card(pricing, plan_definition.rate_card)
                        price = pricing.operation_pricing(card, source)
                        if (
                            price
                            and price.charge
                            and price.charge.type == "flat"
                            and not price.rules
                            and not any(item.required for item in op.dimensions.values())
                            and all(item is not None for item in measures.values())
                        ):
                            metrics = UsageMetrics(
                                operation=source, measures={k: v for k, v in measures.items() if v is not None}
                            )
                    cost = assigned.calculate(metrics, rate_card=plan.rate_card).total if metrics else None
                    operations.append(
                        (name, source, cost, {k: _text(v) for k, v in metrics.measures.items()} if metrics else {})
                    )
                else:
                    feature = assigned_config.entitlements.features.get(source)
                    if kind == "boolean":
                        value = plan.entitlements.get(source)
                        allowed = isinstance(feature, BooleanFeature) and value is not None and value.value is True
                        features[name] = {"allowed": allowed, "reason": None if allowed else "not_entitled"}
                    else:
                        value = plan.entitlements.get(source)
                        if not isinstance(feature, IntegerFeature):
                            features[name] = {
                                "allowed": False,
                                "reason": "capacity_exceeded",
                                "current": 0,
                                "limit": 0,
                                "remaining": 0,
                                "resets_at": None,
                            }
                            continue
                        if source not in counters:
                            raise ConfigError(f"Missing capacity counter '{source}'")
                        current = counters[source](user_id)
                        if type(current) is not int or current < 0 or current > 9007199254740991:
                            raise ValueError("current must be a nonnegative safe integer")
                        limit = (
                            value.value
                            if value is not None and type(value.value) is int and 0 <= value.value <= 9007199254740991
                            else 0
                        )
                        remaining = max(0, limit - current)
                        features[name] = {
                            "allowed": remaining > 0,
                            "reason": None if remaining else "capacity_exceeded",
                            "current": current,
                            "limit": limit,
                            "remaining": remaining,
                            "resets_at": None,
                        }
            requests = [
                {"operation": source, "estimate": cost, "feature": None, "measures": measures}
                for _, source, cost, measures in operations
            ]
            if not requests:
                requests = [{"operation": "usage", "estimate": Decimal(0), "feature": None, "measures": {}}]
            rows = []
            for start in range(0, len(requests), 100):
                chunk = requests[start : start + 100]
                batch = self._credits._store.preview_operations(user_id, chunk, plan.plan_id, version)
                if sorted(row["request_index"] for row in batch) != list(range(len(chunk))):
                    raise StoreError("preview_operations returned an unexpected set of rows")
                rows.extend(sorted(batch, key=lambda row: row["request_index"]))
            quotas = self._credits._store.get_quota_state(user_id)
            repeated: dict[str, Any] = {}
            for (name, source, cost, measures), row in zip(operations, rows, strict=False):
                reason = row["error_code"]
                if reason in ("feature_not_entitled", "operation_not_allowed"):
                    reason = "not_entitled"
                if reason not in (None, "not_entitled", "quota_exceeded", "insufficient_credits", "concurrency_limit"):
                    raise ConfigError(f"Invalid entitlement descriptor '{name}': {reason}")
                candidates = [
                    (q, Decimal(measures.get(q.measure, "1")))
                    for q in quotas
                    if q.operation == source and q.enforcement == "block"
                ]
                candidates = [(q, units) for q, units in candidates if units > 0]
                with localcontext() as context:
                    context.prec = 50
                    candidates.sort(key=lambda pair: pair[0].remaining / pair[1])
                quota, units = candidates[0] if candidates else (None, Decimal(1))
                features[name] = {
                    "allowed": reason is None,
                    "reason": reason,
                    "cost": _text(cost) if cost is not None else None,
                    "limit": _text(quota.limit) if quota else None,
                    "remaining": _text(quota.remaining) if quota else None,
                    "resets_at": quota.window_end if quota else None,
                }
                repeated[name] = (reason, quota.remaining if quota else None, units, cost)
            for name, kind, _ in exposures:
                if kind == "operation" and name not in repeated:
                    repeated[name] = ("not_entitled", None, Decimal(1), None)
            available = rows[0]["spendable"]
            return {"plan": plan.plan_key, "credits": {"available": _text(available)}, "features": features}, {
                "available": available,
                "operations": repeated,
            }

        return self._credits._with_fresh_quote(preview)

    def snapshot(
        self,
        user_id: str,
        *,
        exposure_catalog: Literal["assigned", "active"] = "assigned",
        counters: Mapping[str, Callable[[str], int]] | None = None,
    ) -> dict[str, Any]:
        return self._evaluate(user_id, exposure_catalog, counters or {}, None)[0]

    def check(
        self,
        user_id: str,
        name: str,
        *,
        exposure_catalog: Literal["assigned", "active"] = "assigned",
        counters: Mapping[str, Callable[[str], int]] | None = None,
    ) -> dict[str, Any]:
        return self._evaluate(user_id, exposure_catalog, counters or {}, name)[0]["features"][name]

    def repeated_use(
        self, user_id: str, name: str, *, exposure_catalog: Literal["assigned", "active"] = "assigned"
    ) -> Callable[[int], str | None]:
        _, preview = self._evaluate(user_id, exposure_catalog, {}, name)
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

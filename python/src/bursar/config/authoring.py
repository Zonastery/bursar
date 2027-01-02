"""Normalize public catalog shorthand before semantic validation."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

from bursar.errors import ConfigError

_INTERVAL = re.compile(r"^(?:([0-9]+) )?(second|minute|hour|day|week|month|year)s?$")
_DECIMAL = re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")


def _decimal(value: Any, path: str) -> Any:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return value
    if isinstance(value, float) and not value.is_integer():
        raise ConfigError(f'{path}: write decimals as strings, for example "0.5"')
    if abs(value) <= 2**53 - 1:
        return str(int(value))
    return value


def _interval(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    match = _INTERVAL.fullmatch(value)
    return {"unit": match.group(2), "count": int(match.group(1) or 1)} if match else value


def _whole_numbers(value: Any) -> Any:
    if type(value) is float and value.is_integer() and abs(value) <= 2**53 - 1:
        return int(value)
    if isinstance(value, dict):
        return {key: _whole_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_whole_numbers(item) for item in value]
    return value


def _window(value: Any, _path: str, *, calendar: bool = False) -> Any:
    if isinstance(value, str):
        interval = _interval(value)
        if isinstance(interval, dict):
            return (
                {"type": "calendar", **interval, "timezone": "UTC"}
                if calendar
                else {"type": "plan_assignment", "interval": interval, "timezone": "UTC"}
            )
    if isinstance(value, dict):
        for field in ("interval", "duration"):
            if field in value:
                value[field] = _interval(value[field])
    return value


def _expiry(value: Any, path: str) -> Any:
    if isinstance(value, str):
        if value in ("never", "subscription_end"):
            return {"type": value}
        interval = _interval(value)
        if isinstance(interval, dict):
            return {"type": "after_grant", "interval": interval, "timezone": "UTC"}
    if isinstance(value, dict):
        if "interval" in value:
            value["interval"] = _interval(value["interval"])
        if "window" in value:
            value["window"] = _window(value["window"], path + ".window")
    return value


def _charge(value: Any, path: str) -> Any:
    if type(value) in (str, int, float):
        if isinstance(value, str) and not _DECIMAL.fullmatch(value):
            return {"type": "expression", "formula": value}
        return {"type": "flat", "amount": _decimal(value, path)}
    if isinstance(value, dict):
        for key in ("amount", "rate", "units", "unit_size"):
            if key in value:
                value[key] = _decimal(value[key], path + "." + key)
        for index, tier in enumerate(value.get("tiers", []) if isinstance(value.get("tiers"), list) else []):
            if isinstance(tier, dict):
                for key in ("up_to", "rate"):
                    if key in tier:
                        tier[key] = _decimal(tier[key], f"{path}.tiers[{index}].{key}")
        if isinstance(value.get("components"), list):
            value["components"] = [_charge(v, f"{path}.components[{i}]") for i, v in enumerate(value["components"])]
    return value


def _matcher(value: Any, path: str) -> Any:
    if isinstance(value, list):
        return {"op": "in", "values": [_decimal(item, f"{path}[{index}]") for index, item in enumerate(value)]}
    if not isinstance(value, dict):
        return {"op": "eq", "value": _decimal(value, path)}
    if value.get("op") in ("eq", "prefix") and "value" in value:
        value["value"] = _decimal(value["value"], path + ".value")
    elif value.get("op") in ("in", "not_in") and isinstance(value.get("values"), list):
        value["values"] = [_decimal(item, f"{path}.values[{index}]") for index, item in enumerate(value["values"])]
    for key in ("gt", "gte", "lt", "lte"):
        if key in value:
            value[key] = _decimal(value[key], path + "." + key)
    return value


def _measure(value: Any, path: str) -> Any:
    if isinstance(value, str):
        return {"unit": value}
    if isinstance(value, dict) and "default" in value:
        value["default"] = _decimal(value["default"], path + ".default")
    return value


def _feature(value: Any, _path: str) -> Any:
    if type(value) in (bool, int, str):
        return {
            "type": "boolean" if type(value) is bool else "integer" if type(value) is int else "string",
            "default": value,
        }
    return value


def _range(value: Any, path: str, *, decimal: bool = False) -> Any:
    if type(value) in (int, float, str):
        value = _decimal(value, path) if decimal else value
        return {"minimum": value, "maximum": value, "default": value}
    if decimal and isinstance(value, dict):
        for key in ("minimum", "maximum", "default"):
            if key in value:
                value[key] = _decimal(value[key], path + "." + key)
    return value


def _interval_form(value: Any, _path: str) -> Any:
    return _interval(value)


def _dimension(value: Any, _path: str) -> Any:
    return {"type": value, "required": True} if isinstance(value, str) else value


def _calendar_window(value: Any, path: str) -> Any:
    return _window(value, path, calendar=True)


def _decimal_range(value: Any, path: str) -> Any:
    return _range(value, path, decimal=True)


_INTERVAL_SCHEMA = {
    "type": "string",
    "pattern": r"^(?:[0-9]+ )?(?:second|minute|hour|day|week|month|year)s?$",
    "description": "A unit or whole-number duration, such as 3 months.",
}
_CHARGE_SCHEMA = {
    "anyOf": [{"type": "string"}, {"type": "integer", "minimum": 0, "maximum": 2**53 - 1}],
    "description": "A flat decimal price or an expression.",
}
_SCALAR_SCHEMA = {
    "anyOf": [
        {"type": "string"},
        {"type": "boolean"},
        {"type": "integer", "minimum": -(2**53 - 1), "maximum": 2**53 - 1},
    ]
}
_FORM_SCHEMAS = {
    _decimal: {"type": "integer", "minimum": -(2**53 - 1), "maximum": 2**53 - 1},
    _interval_form: _INTERVAL_SCHEMA,
    _window: _INTERVAL_SCHEMA,
    _calendar_window: _INTERVAL_SCHEMA,
    _expiry: {"type": "string", "pattern": r"^(?:never|subscription_end|(?:[0-9]+ )?(?:day|week|month|year)s?)$"},
    _charge: _CHARGE_SCHEMA,
    _measure: {"type": "string"},
    _dimension: {"enum": ["string", "number", "boolean"]},
    _feature: {"anyOf": [{"type": "boolean"}, {"type": "integer"}, {"type": "string"}]},
    _matcher: {"anyOf": [_SCALAR_SCHEMA, {"type": "array", "items": _SCALAR_SCHEMA, "minItems": 1}]},
}


_SHORT_FORMS = (
    ("catalog.past_due_grace", _interval_form),
    ("credits.on_signup", _decimal),
    ("credits.display.units_per_major", _decimal),
    ("credits.buckets.*.expiry", _expiry),
    ("credits.grant_programs.*.awards.*.amount", _decimal),
    ("credits.grant_programs.*.awards.*.expiry", _expiry),
    ("pricing.operations.*.measures.*", _measure),
    ("pricing.operations.*.dimensions.*", _dimension),
    ("pricing.operations.*.charge", _charge),
    ("pricing.operations.*.rules.*.charge", _charge),
    ("pricing.operations.*.rules.*.when.*", _matcher),
    ("pricing.rate_cards.*.operations.*.charge", _charge),
    ("pricing.rate_cards.*.operations.*.rules.*.charge", _charge),
    ("pricing.rate_cards.*.operations.*.rules.*.when.*", _matcher),
    ("entitlements.features.*", _feature),
    ("plans.*.credit_line", _decimal),
    ("plans.*.credit_allowance.amount", _decimal),
    ("plans.*.credit_allowance.window", _window),
    ("plans.*.quotas.*.limit", _decimal),
    ("plans.*.quotas.*.window", _window),
    ("commerce.offers.*.billing_interval", _interval_form),
    ("commerce.offers.*.trial", _interval_form),
    ("commerce.offers.*.credits_per_unit", _decimal),
    ("commerce.offers.*.quantity", _range),
    ("commerce.offers.*.expiry", _expiry),
    ("commerce.offers.*.cycle_grant.amount", _decimal),
    ("commerce.offers.*.cycle_grant.expiry", _expiry),
    ("commerce.auto_recharge.balance_below", _decimal_range),
    ("commerce.auto_recharge.quantity", _range),
    ("commerce.auto_recharge.limits.window", _calendar_window),
    ("commerce.auto_recharge.limits.cooldown", _interval_form),
)


def _expand(node: Any, parts: list[str], form: Any, path: str = "") -> None:
    key, *rest = parts
    if key != "*":
        keys = [key] if isinstance(node, dict) and key in node else []
    else:
        keys = list(node) if isinstance(node, dict) else range(len(node)) if isinstance(node, list) else []
    container: Any = node
    for name in keys:
        value = container[name]
        here = f"{path}[{name}]" if isinstance(node, list) else f"{path}.{name}" if path else str(name)
        if rest:
            _expand(value, rest, form, here)
        else:
            container[name] = form(value, here)


def _shortforms(node: Any) -> None:
    for path, form in _SHORT_FORMS:
        _expand(node, path.split("."), form)


def _has_type(entries: Any, kind: str) -> bool:
    return isinstance(entries, dict) and any(
        isinstance(entry, dict) and entry.get("type") == kind for entry in entries.values()
    )


def _normalize_commerce(result: dict[str, Any]) -> None:
    commerce = result.get("commerce")
    if not isinstance(commerce, dict):
        return
    if commerce.get("subscription_changes") is None and _has_type(commerce.get("offers"), "subscription"):
        # Paddle cannot schedule a change for the renewal.
        at_renewal = () if _has_type(commerce.get("providers"), "paddle") else ("downgrade", "cadence_change")
        commerce["subscription_changes"] = {
            key: {
                "effective": "renewal" if key in at_renewal else "immediate",
                "proration": "none" if key in at_renewal else "prorated",
                "payment_failure": "prevent_change",
            }
            for key in ("upgrade", "downgrade", "lateral", "cadence_change")
        }
    auto = commerce.get("auto_recharge")
    if isinstance(auto, dict):
        auto.setdefault("quantity", {"minimum": 1, "maximum": 1, "default": 1})
        if isinstance(auto["quantity"], dict):
            auto["quantity"].setdefault("minimum", 1)
            auto["quantity"].setdefault("default", 1)
        limits = auto.get("limits")
        if isinstance(limits, dict):
            limits.setdefault("cooldown", {"unit": "hour", "count": 1})


def _normalize_credits(result: dict[str, Any]) -> None:
    credits = result.setdefault("credits", {})
    if not isinstance(credits, dict):
        raise ConfigError("credits must be an object")
    has_signup = "on_signup" in credits
    signup = credits.pop("on_signup", None)
    if "buckets" not in credits:
        credits["buckets"] = {"default": {"priority": 0}}
        credits.setdefault("default_bucket", "default")
    elif (
        credits.get("default_bucket") is None and isinstance(credits["buckets"], dict) and len(credits["buckets"]) == 1
    ):
        credits["default_bucket"] = next(iter(credits["buckets"]))
    if has_signup and signup is not None:
        if not isinstance(credits.get("default_bucket"), str):
            raise ConfigError("credits.on_signup requires credits.default_bucket")
        programs = credits.setdefault("grant_programs", {})
        if (
            not isinstance(programs, dict)
            or "signup" in programs
            or any(
                isinstance(program, dict) and program.get("trigger") == "account_created"
                for program in programs.values()
            )
        ):
            raise ConfigError("credits.on_signup conflicts with an account_created grant program")
        programs["signup"] = {
            "trigger": "account_created",
            "awards": [{"amount": signup, "bucket": credits["default_bucket"]}],
        }


def _normalize_measures(operation: dict[str, Any]) -> None:
    measures = operation.get("measures")
    if "measures" not in operation or measures == {}:
        operation["measures"] = {"jobs": {"unit": "job", "default": "1"}}


def _normalize_pricing(result: dict[str, Any]) -> None:
    pricing = result.get("pricing")
    if isinstance(pricing, dict) and isinstance(pricing.get("operations"), dict):
        cards = pricing.setdefault("rate_cards", {})
        if not isinstance(cards, dict):
            raise ConfigError("pricing.rate_cards must be an object")
        shorthand: dict[str, Any] = {}
        for key, operation in pricing["operations"].items():
            if not isinstance(operation, dict):
                continue
            _normalize_measures(operation)
            price = {field: operation.pop(field) for field in ("rules", "charge") if field in operation}
            if price:
                shorthand[key] = price
        if shorthand:
            standard = cards.setdefault("standard", {"operations": {}})
            if isinstance(standard, dict):
                if standard.get("extends") is not None:
                    raise ConfigError(
                        "pricing.rate_cards.standard must not extend another card when operations carry prices"
                    )
                operations = standard.setdefault("operations", {})
                if isinstance(operations, dict):
                    for key, value in shorthand.items():
                        operations.setdefault(key, value)
            for card_key, card in cards.items():
                if not isinstance(card, dict):
                    raise ConfigError(f"pricing.rate_cards.{card_key} must be an object")
                if card_key != "standard" and card.get("extends") is None:
                    card["extends"] = "standard"


def _normalize_quotas(plan_key: str, plan: dict[str, Any], pricing: dict[str, Any]) -> None:
    quotas, operations = plan.get("quotas", {}), pricing.get("operations", {})
    if not isinstance(quotas, dict) or not isinstance(operations, dict):
        return
    for quota_key, quota in quotas.items():
        if not isinstance(quota, dict):
            continue
        if "operation" not in quota:
            if quota_key not in operations:
                raise ConfigError(
                    f"plans.{plan_key}.quotas.{quota_key}.operation is required; possible values: {sorted(operations)}"
                )
            quota["operation"] = quota_key
        operation = operations.get(quota["operation"]) if isinstance(quota["operation"], str) else None
        measures = operation.get("measures", {}) if isinstance(operation, dict) else {}
        if "measure" not in quota:
            if len(measures) != 1:
                raise ConfigError(
                    f"plans.{plan_key}.quotas.{quota_key}.measure is required; possible values: {sorted(measures)}"
                )
            quota["measure"] = next(iter(measures))
        quota.setdefault("enforcement", "block")


def _normalize_plans(result: dict[str, Any]) -> None:
    pricing = result.get("pricing")
    plans = result.get("plans", {})
    if isinstance(plans, dict):
        for plan_key, plan in plans.items():
            if not isinstance(plan, dict):
                continue
            if type(plan.get("concurrency")) is int:
                plan["concurrency"] = {"max_in_flight": plan["concurrency"]}
            if isinstance(pricing, dict) and isinstance(pricing.get("rate_cards"), dict):
                cards = pricing["rate_cards"]
                if plan.get("rate_card") is None:
                    if "standard" in cards:
                        plan["rate_card"] = "standard"
                    elif len(cards) == 1:
                        plan["rate_card"] = next(iter(cards))
                _normalize_quotas(plan_key, plan, pricing)


def _infer_provider_types(result: dict[str, Any]) -> None:
    commerce = result.get("commerce")
    if not isinstance(commerce, dict):
        return
    providers = commerce.get("providers")
    offers = commerce.get("offers")
    if not isinstance(providers, dict) or not isinstance(offers, dict):
        return
    for offer in offers.values():
        references = offer.get("providers") if isinstance(offer, dict) else None
        if not isinstance(references, dict):
            continue
        for key, reference in references.items():
            provider = providers.get(key)
            if not isinstance(reference, dict) or not isinstance(provider, dict) or "type" in reference:
                continue
            provider_type = provider.get("type")
            kind = (
                {"stripe": "stripe_price", "dodo": "dodo_product", "paddle": "paddle_price"}.get(provider_type)
                if isinstance(provider_type, str)
                else None
            )
            if kind is not None:
                reference["type"] = kind


def _scope_scalar_ids(result: dict[str, Any], environment: str | None) -> None:
    if environment is None:
        return
    commerce = result.get("commerce", {})
    if not isinstance(commerce, dict) or not isinstance(commerce.get("offers", {}), dict):
        return
    for offer in commerce.get("offers", {}).values():
        if not isinstance(offer, dict) or not isinstance(offer.get("providers"), dict):
            continue
        for reference in offer["providers"].values():
            if not isinstance(reference, dict):
                continue
            for field in ("price_id", "product_id", "external_id"):
                value = reference.get(field)
                if isinstance(value, str):
                    reference[field] = {environment: value}


def normalize_config(data: dict[str, Any], environment: str | None = None) -> dict[str, Any]:
    if environment is not None and environment not in ("test", "live", "sandbox"):
        raise ConfigError("environment must be test, live, or sandbox")
    result = _whole_numbers(deepcopy(data))
    catalog = result.get("catalog")
    if isinstance(catalog, dict) and catalog.get("subscription_end_plan") is None:
        catalog["subscription_end_plan"] = catalog.get("default_plan")
    _shortforms(result)
    _normalize_credits(result)
    _normalize_pricing(result)
    _normalize_plans(result)
    _normalize_commerce(result)
    _scope_scalar_ids(result, environment)
    _infer_provider_types(result)
    return result


def _wrap(value: dict[str, Any], alternative: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [value, alternative]}


def _apply_place(node: dict[str, Any], parts: list[str], short: dict[str, Any], defs: dict[str, Any]) -> None:
    if "$ref" in node:
        _apply_place(defs[node["$ref"].split("/")[-1]], parts, short, defs)
    for branch in (*node.get("anyOf", []), *node.get("oneOf", [])):
        if isinstance(branch, dict):
            _apply_place(branch, parts, short, defs)
    if not parts:
        return
    key, *remaining = parts
    children: list[tuple[dict[str, Any], str]] = []
    if key == "*":
        children.extend(
            (node, field) for field in ("additionalProperties", "items") if isinstance(node.get(field), dict)
        )
    elif isinstance(node.get("properties"), dict) and key in node["properties"]:
        children.append((node["properties"], key))
    for parent, field in children:
        if remaining:
            _apply_place(parent[field], remaining, short, defs)
        else:
            parent[field] = _wrap(parent[field], deepcopy(short))


def authoring_json_schema() -> dict[str, Any]:
    """Build the editor schema from the models and the authoring forms."""
    from bursar.config.types import _config_json_schema, _StandardJsonSchema

    schema = _config_json_schema(_StandardJsonSchema)
    defs = schema["$defs"]
    short_interval = _INTERVAL_SCHEMA

    # Scalar ranges expand to all three fields, so use their existing bounds.
    def scalar_constraint(definition: str) -> dict[str, Any]:
        prop = deepcopy(defs[definition]["properties"]["maximum"])
        prop.pop("title", None)
        return prop

    form_schemas = {
        **_FORM_SCHEMAS,
        _range: scalar_constraint("IntegerRange"),
        _decimal_range: {
            "anyOf": [
                {"type": "integer", "minimum": 0, "maximum": 10**14 - 1},
                scalar_constraint("DecimalRange"),
            ]
        },
    }

    charge_short = _CHARGE_SCHEMA
    op = defs["OperationDefinition"]["properties"]
    op["charge"] = deepcopy(defs["OperationPricing"]["properties"]["charge"])
    op["rules"] = deepcopy(defs["OperationPricing"]["properties"]["rules"])
    defs["CreditsConfig"]["properties"]["on_signup"] = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    # Composite forms expand their own decimal, interval, and component fields.
    for definition, fields in (
        ("MeasureDefinition", ("default",)),
        ("FlatCharge", ("amount",)),
        ("PerUnitCharge", ("rate", "unit_size")),
        ("PackageCharge", ("units", "amount")),
        ("GraduatedTier", ("up_to", "rate")),
        ("RangeMatcher", ("gt", "gte", "lt", "lte")),
        ("DecimalRange", ("minimum", "maximum", "default")),
    ):
        for field in fields:
            props = defs[definition]["properties"]
            props[field] = _wrap(props[field], _FORM_SCHEMAS[_decimal])
    for definition, field in (
        ("AfterGrantExpiry", "interval"),
        ("PlanAssignmentWindow", "interval"),
        ("RollingWindow", "duration"),
    ):
        props = defs[definition]["properties"]
        props[field] = _wrap(props[field], short_interval)
    end_window = defs["EndOfWindowExpiry"]["properties"]
    end_window["window"] = _wrap(end_window["window"], short_interval)
    components = defs["SumCharge"]["properties"]["components"]
    components["items"] = _wrap(components["items"], charge_short)
    for name in ("EqualMatcher", "PrefixMatcher", "InMatcher", "NotInMatcher"):
        props = defs[name]["properties"]
        if name in ("EqualMatcher", "PrefixMatcher"):
            props["value"] = _wrap(props["value"], _FORM_SCHEMAS[_decimal])
        else:
            props["values"]["items"] = _wrap(props["values"]["items"], _FORM_SCHEMAS[_decimal])
    for definition, fields in (
        ("QuotaDefinition", ("operation", "measure", "enforcement")),
        ("AutoRechargeGuardrails", ("quantity",)),
        ("AutoRechargeLimits", ("cooldown",)),
    ):
        defs[definition]["required"] = [key for key in defs[definition].get("required", []) if key not in fields]
    defs["IntegerRange"]["required"] = ["maximum"]

    for path, form in _SHORT_FORMS:
        _apply_place(schema, path.split("."), form_schemas[form], defs)
    return schema

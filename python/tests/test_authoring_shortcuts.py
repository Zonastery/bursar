from copy import deepcopy
from decimal import Decimal

import pytest

from bursar.config import ConfigError, canonical_bursar_config_dict
from bursar.engine import PricingEngine
from bursar.metrics import UsageMetrics


def catalog() -> dict:
    return {
        "version": 1,
        "catalog": {"default_plan": "free"},
        "credits": {"on_signup": None},
        "pricing": {"operations": {"report": {"charge": {"type": "flat", "amount": "2"}}}},
        "plans": {"free": {"display_name": "Free", "allowed_operations": ["report"]}},
    }


def test_inline_charge_creates_standard_and_other_cards_inherit_it() -> None:
    raw = catalog()
    raw["pricing"]["rate_cards"] = {"custom": {"operations": {}}}
    compiled = canonical_bursar_config_dict(raw)
    assert compiled["plans"]["free"]["rate_card"] == "standard"
    assert compiled["pricing"]["rate_cards"]["custom"]["extends"] == "standard"
    assert PricingEngine.from_dict(compiled).calculate(UsageMetrics(operation="report")).total == Decimal(2)
    assert canonical_bursar_config_dict(compiled) == compiled


def test_inline_is_base_for_roots_and_explicit_inherited_price_wins() -> None:
    raw = catalog()
    price = {"charge": {"type": "flat", "amount": "3"}}
    raw["pricing"]["rate_cards"] = {
        "basic": {"operations": {}},
        "premium": {"extends": "basic", "operations": {"report": price}},
        "other": {"operations": {}},
    }
    raw["pricing"]["rate_cards"]["standard"] = {"operations": {"report": price}}
    raw["plans"]["free"]["rate_card"] = "premium"
    config = canonical_bursar_config_dict(raw)
    engine = PricingEngine.from_dict(config)
    assert engine.calculate(UsageMetrics(operation="report"), rate_card="premium").total == Decimal(3)
    assert engine.calculate(UsageMetrics(operation="report"), rate_card="other").total == Decimal(3)
    assert canonical_bursar_config_dict(config) == config


def test_invalid_inline_fraction_names_original_path() -> None:
    raw = catalog()
    raw["pricing"]["operations"]["report"]["charge"] = 0.5
    with pytest.raises(ConfigError, match=r"pricing.operations.report.charge.*write decimals as strings") as exc:
        canonical_bursar_config_dict(raw)
    assert exc.value.errors()[0]["loc"] == ()
    raw["pricing"]["operations"]["report"]["charge"] = True
    with pytest.raises(ConfigError, match=r"pricing.operations.report.charge") as exc:
        canonical_bursar_config_dict(raw)
    assert exc.value.errors()[0]["loc"][:4] == ("pricing", "operations", "report", "charge")


def test_invalid_inline_formula_names_original_path_without_synthetic_location() -> None:
    raw = catalog()
    raw["pricing"]["operations"]["report"]["charge"] = "missing * 2"
    with pytest.raises(ConfigError, match=r"pricing.operations.report.charge") as exc:
        canonical_bursar_config_dict(raw)
    assert exc.value.errors()[0]["loc"] == ()


@pytest.mark.parametrize("name,value", [("limit", 5), ("quantity", 5), ("window", "month")])
def test_user_chosen_feature_names_do_not_change_values(name, value) -> None:
    from jsonschema import validate

    from bursar.config.authoring import authoring_json_schema

    raw = {
        "version": 1,
        "catalog": {"default_plan": "p"},
        "entitlements": {"features": {name: value}},
        "plans": {"p": {"display_name": "P", "features": {name: value}}},
    }
    validate(raw, authoring_json_schema())
    assert canonical_bursar_config_dict(raw)["plans"]["p"]["features"][name] == value


def test_operation_named_charge_keeps_its_concurrency_limit() -> None:
    from jsonschema import validate

    from bursar.config.authoring import authoring_json_schema

    raw = {
        "version": 1,
        "catalog": {"default_plan": "p"},
        "pricing": {"operations": {"charge": {"charge": 2}}},
        "plans": {
            "p": {"display_name": "P", "allowed_operations": "all", "concurrency": {"operations": {"charge": 3}}}
        },
    }
    validate(raw, authoring_json_schema())
    assert canonical_bursar_config_dict(raw)["plans"]["p"]["concurrency"]["operations"]["charge"] == 3


def test_plan_named_trial_remains_a_plan() -> None:
    from jsonschema import validate

    from bursar.config.authoring import authoring_json_schema

    raw = {"version": 1, "catalog": {"default_plan": "trial"}, "plans": {"trial": {"display_name": "Trial"}}}
    validate(raw, authoring_json_schema())
    assert canonical_bursar_config_dict(raw)["catalog"]["default_plan"] == "trial"


def test_whole_float_is_accepted_and_numeric_matcher_fraction_must_be_quoted() -> None:
    from jsonschema import ValidationError, validate

    from bursar.config.authoring import authoring_json_schema

    raw = catalog()
    raw["pricing"]["operations"]["report"]["charge"] = 2.0
    assert PricingEngine.from_dict(raw).calculate(UsageMetrics(operation="report")).total == 2
    operation = raw["pricing"]["operations"]["report"]
    operation["dimensions"] = {"size": "number"}
    operation["rules"] = [{"when": {"size": 0.5}, "charge": 1}]
    with pytest.raises(ConfigError, match=r"pricing.operations.report.rules\[0\].when.size.*write decimals as strings"):
        canonical_bursar_config_dict(raw)
    with pytest.raises(ValidationError):
        validate(raw, authoring_json_schema())
    operation["rules"][0]["when"]["size"] = 1
    validate(raw, authoring_json_schema())
    canonical_bursar_config_dict(raw)


@pytest.mark.parametrize(
    "matcher", [4, [4, 5], {"op": "eq", "value": 4}, {"op": "prefix", "value": 4}, {"op": "in", "values": [4, 5]}]
)
def test_whole_matcher_values_are_strings_for_string_dimensions(matcher) -> None:
    from jsonschema import validate

    from bursar.config.authoring import authoring_json_schema

    raw = catalog()
    operation = raw["pricing"]["operations"]["report"]
    operation["dimensions"] = {"version": "string"}
    operation["rules"] = [{"when": {"version": matcher}, "charge": 1}]
    validate(raw, authoring_json_schema())
    config = canonical_bursar_config_dict(raw)
    when = config["pricing"]["rate_cards"]["standard"]["operations"]["report"]["rules"][0]["when"]["version"]
    assert when.get("value", when.get("values")) in ("4", ["4", "5"])


@pytest.mark.parametrize("dimension", ["string", "number", "boolean"])
@pytest.mark.parametrize(
    "matcher",
    [0.5, [1, 0.5], {"op": "eq", "value": 0.5}, {"op": "prefix", "value": 0.5}, {"op": "in", "values": [0.5]}],
)
def test_fraction_matchers_require_quotes_for_all_dimension_types(dimension, matcher) -> None:
    raw = catalog()
    operation = raw["pricing"]["operations"]["report"]
    operation["dimensions"] = {"version": dimension}
    operation["rules"] = [{"when": {"version": matcher}, "charge": 1}]
    with pytest.raises(ConfigError, match="write decimals as strings"):
        canonical_bursar_config_dict(raw)


def test_standard_cannot_inherit_when_inline_prices_exist() -> None:
    raw = catalog()
    raw["pricing"]["rate_cards"] = {"standard": {"extends": "other"}, "other": {}}
    with pytest.raises(ConfigError, match="standard must not extend"):
        canonical_bursar_config_dict(raw)


def test_measure_defaults_are_used_in_pricing() -> None:
    raw = catalog()
    raw["pricing"]["operations"]["report"] = {
        "measures": {"items": {"unit": "item", "default": 3}},
        "charge": "items * 2",
    }
    result = PricingEngine.from_dict(raw).calculate(UsageMetrics(operation="report"))
    assert result.total == Decimal(6)
    assert result.breakdown["measures"] == {"items": "3"}


def test_unknown_provider_fields_are_rejected() -> None:
    raw = catalog()
    raw["pricing"]["operations"]["report"].pop("charge")
    raw["pricing"]["rate_cards"] = {"only": {"operations": {"report": {"charge": {"type": "flat", "amount": "4"}}}}}
    assert canonical_bursar_config_dict(raw)["plans"]["free"]["rate_card"] == "only"
    assert "signup" not in canonical_bursar_config_dict(raw)["credits"]["grant_programs"]
    bad = deepcopy(raw)
    bad["commerce"] = {
        "providers": {"stripe": {"type": "stripe"}},
        "offers": {
            "pack": {
                "type": "topup",
                "display_name": "Pack",
                "price": {"amount_minor": 100, "currency": "USD"},
                "credits_per_unit": "10",
                "bucket": "default",
                "providers": {"stripe": {"product_id": "wrong"}},
            }
        },
    }
    with pytest.raises(ConfigError):
        canonical_bursar_config_dict(bad)


def test_declared_provider_infers_reference_kind_and_rejects_conflicts() -> None:
    raw = catalog()
    raw["commerce"] = {
        "providers": {"stripe": {"type": "stripe"}, "dodo": {"type": "dodo"}},
        "offers": {
            "stripe_pack": {
                "type": "topup",
                "display_name": "Stripe",
                "price": {"amount_minor": 100, "currency": "USD"},
                "credits_per_unit": "10",
                "bucket": "default",
                "providers": {"stripe": {"price_id": "stripe_price"}},
            },
            "dodo_pack": {
                "type": "topup",
                "display_name": "Dodo",
                "price": {"amount_minor": 100, "currency": "USD"},
                "credits_per_unit": "10",
                "bucket": "default",
                "providers": {"dodo": {"product_id": "dodo_product"}},
            },
        },
    }
    result = canonical_bursar_config_dict(raw)
    offers = result["commerce"]["offers"]
    assert offers["stripe_pack"]["providers"]["stripe"]["type"] == "stripe_price"
    assert offers["dodo_pack"]["providers"]["dodo"]["type"] == "dodo_product"
    assert canonical_bursar_config_dict(result) == result
    raw["commerce"]["offers"]["stripe_pack"]["providers"]["stripe"]["type"] = "dodo_product"
    with pytest.raises(ConfigError):
        canonical_bursar_config_dict(raw)


def test_quota_operation_must_be_a_name() -> None:
    raw = catalog()
    raw["plans"]["free"]["quotas"] = {"report": {"operation": ["report"], "limit": 1, "window": "month"}}
    with pytest.raises(ConfigError, match=r"plans.free.quotas.report.measure is required"):
        canonical_bursar_config_dict(raw)


@pytest.mark.parametrize("value", ["٣ hours", "3٣ hours"])
def test_interval_shorthand_rejects_unicode_digits(value: str) -> None:
    from jsonschema import ValidationError, validate

    from bursar.config.authoring import authoring_json_schema

    raw = catalog()
    raw["catalog"]["past_due_grace"] = value
    with pytest.raises(ValidationError):
        validate(raw, authoring_json_schema())
    with pytest.raises(ConfigError):
        canonical_bursar_config_dict(raw)


@pytest.mark.parametrize(
    "value,valid",
    [
        ("-0.0000000", True),
        ("0.1234560", True),
        ("99999999999999.999999", True),
        (99999999999999, True),
        ("-0.1", False),
        ("0.0000001", False),
        ("100000000000000", False),
        (100000000000000, False),
        ("3٣", False),
    ],
)
def test_balance_below_scalar_matches_expanded_range(value, valid: bool) -> None:
    from jsonschema import Draft202012Validator
    from pydantic import ValidationError

    from bursar.config.authoring import authoring_json_schema, normalize_config
    from bursar.config.types import DecimalRange

    schema = authoring_json_schema()
    scalar = schema["$defs"]["AutoRechargeGuardrails"]["properties"]["balance_below"]
    assert Draft202012Validator({**scalar, "$defs": schema["$defs"]}).is_valid(value) is valid
    expanded = normalize_config({"commerce": {"auto_recharge": {"balance_below": value}}})["commerce"]
    expanded = expanded["auto_recharge"]["balance_below"]
    if valid:
        DecimalRange.model_validate(expanded)
    else:
        with pytest.raises(ValidationError):
            DecimalRange.model_validate(expanded)


@pytest.mark.parametrize("value,valid", [(1, True), (2147483647, True), (0, False), (2147483648, False)])
def test_quantity_scalar_matches_expanded_range(value: int, valid: bool) -> None:
    from jsonschema import Draft202012Validator
    from pydantic import ValidationError

    from bursar.config.authoring import authoring_json_schema, normalize_config
    from bursar.config.types import IntegerRange

    schema = authoring_json_schema()
    for definition in ("AutoRechargeGuardrails", "TopupOffer"):
        scalar = schema["$defs"][definition]["properties"]["quantity"]
        assert Draft202012Validator({**scalar, "$defs": schema["$defs"]}).is_valid(value) is valid
    expanded = normalize_config({"commerce": {"auto_recharge": {"quantity": value}}})["commerce"]
    expanded = expanded["auto_recharge"]["quantity"]
    if valid:
        IntegerRange.model_validate(expanded)
    else:
        with pytest.raises(ValidationError):
            IntegerRange.model_validate(expanded)

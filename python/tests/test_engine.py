from decimal import Decimal

import pytest

from bursar.config import ConfigError
from bursar.engine import PricingEngine
from bursar.metrics import UsageMetrics


def base_config() -> dict:
    return {
        "version": 1,
        "pricing": {
            "operations": {
                "completion": {
                    "measures": {
                        "input_tokens": {"unit": "token", "default": "0"},
                        "output_tokens": {"unit": "token", "default": "0"},
                    },
                    "dimensions": {"model": {"type": "string"}},
                }
            },
            "rate_cards": {
                "standard": {
                    "operations": {
                        "completion": {
                            "rules": [
                                {
                                    "when": {"model": {"op": "prefix", "value": "gpt-"}},
                                    "charge": {
                                        "type": "per_unit",
                                        "measure": "input_tokens",
                                        "rate": "2",
                                    },
                                }
                            ],
                            "charge": {
                                "type": "sum",
                                "components": [
                                    {
                                        "type": "per_unit",
                                        "measure": "input_tokens",
                                        "rate": "1",
                                    },
                                    {
                                        "type": "per_unit",
                                        "measure": "output_tokens",
                                        "rate": "1",
                                    },
                                ],
                            },
                        }
                    }
                }
            },
        },
        "credits": {},
    }


def test_per_unit_half_micro_rounds_up() -> None:
    config = base_config()
    price = config["pricing"]["rate_cards"]["standard"]["operations"]["completion"]
    price["rules"] = []
    price["charge"] = {"type": "per_unit", "measure": "input_tokens", "unit_size": "11", "rate": "0.0000165"}
    result = PricingEngine.from_dict(config).calculate(
        UsageMetrics(operation="completion", measures={"input_tokens": Decimal("5")}, dimensions={"model": "other"})
    )
    assert result.total == Decimal("0.000008")


def test_typed_match_rule_wins() -> None:
    engine = PricingEngine.from_dict(base_config())
    result = engine.calculate(
        UsageMetrics(
            operation="completion",
            measures={"input_tokens": Decimal("2")},
            dimensions={"model": "gpt-fast"},
        )
    )
    assert result.total == Decimal("4.000000")


def test_nearest_inherited_charge_preserves_requested_rate_card() -> None:
    config = base_config()
    cards = config["pricing"]["rate_cards"]
    cards["team"] = {
        "extends": "standard",
        "operations": {"completion": {"charge": {"type": "flat", "amount": "7"}}},
    }
    cards["trial"] = {"extends": "team", "operations": {}}
    engine = PricingEngine.from_dict(config)
    result = engine.calculate(
        UsageMetrics(operation="completion", dimensions={"model": "gpt-fast"}, measures={"input_tokens": 1}),
        rate_card="trial",
    )
    assert result.total == Decimal("7.000000")
    assert result.breakdown["rate_card"] == "trial"


def test_unmatched_charge_is_explicit() -> None:
    engine = PricingEngine.from_dict(base_config())
    result = engine.calculate(
        UsageMetrics(
            operation="completion",
            measures={"input_tokens": Decimal("2"), "output_tokens": Decimal("1")},
            dimensions={"model": "other"},
        )
    )
    assert result.total == Decimal("3.000000")


def test_undeclared_usage_is_recorded_but_not_priced() -> None:
    engine = PricingEngine.from_dict(base_config())
    result = engine.calculate(
        UsageMetrics(
            operation="completion",
            measures={"input_tokens": 2, "output_tokens": 1, "extra_tokens": 999},
            dimensions={"model": "other", "region": "north"},
        )
    )
    assert result.total == Decimal("3.000000")
    assert result.breakdown["measures"]["extra_tokens"] == "999"
    assert result.breakdown["dimensions"]["region"] == "north"


def test_declared_fields_remain_required_and_typed() -> None:
    config = base_config()
    definition = config["pricing"]["operations"]["completion"]
    definition["measures"]["input_tokens"].pop("default")
    definition["dimensions"]["model"]["required"] = True
    engine = PricingEngine.from_dict(config)
    with pytest.raises(ConfigError, match="requires dimension 'model'"):
        engine.calculate(UsageMetrics(operation="completion", measures={"input_tokens": 1, "extra": 9}))
    with pytest.raises(ConfigError, match="requires usage measure 'input_tokens'"):
        engine.calculate(UsageMetrics(operation="completion", measures={"extra": 9}, dimensions={"model": "x"}))
    with pytest.raises(ConfigError, match="dimension 'model' must be string"):
        engine.calculate(UsageMetrics(operation="completion", measures={"input_tokens": 1}, dimensions={"model": True}))


def test_unmatched_rejects_when_configured() -> None:
    config = base_config()
    del config["pricing"]["rate_cards"]["standard"]["operations"]["completion"]["charge"]
    engine = PricingEngine.from_dict(config)
    with pytest.raises(ConfigError, match="no price rule"):
        engine.calculate(
            UsageMetrics(
                operation="completion",
                measures={"input_tokens": Decimal("1")},
                dimensions={"model": "other"},
            )
        )


@pytest.mark.parametrize(
    ("charge", "measure", "expected"),
    [
        ({"type": "flat", "amount": "3.000000"}, Decimal("7"), Decimal("3.000000")),
        (
            {
                "type": "package",
                "measure": "input_tokens",
                "units": "10",
                "amount": "2",
                "rounding": "ceil",
            },
            Decimal("11"),
            Decimal("4.000000"),
        ),
        (
            {
                "type": "graduated",
                "measure": "input_tokens",
                "tiers": [
                    {"up_to": "10", "rate": "1"},
                    {"up_to": None, "rate": "2"},
                ],
            },
            Decimal("15"),
            Decimal("20.000000"),
        ),
        (
            {
                "type": "volume",
                "measure": "input_tokens",
                "tiers": [
                    {"up_to": "10", "rate": "2"},
                    {"up_to": None, "rate": "1"},
                ],
            },
            Decimal("15"),
            Decimal("15.000000"),
        ),
    ],
)
def test_typed_charge_rules(charge: dict, measure: Decimal, expected: Decimal) -> None:
    config = base_config()
    config["pricing"]["rate_cards"]["standard"]["operations"]["completion"]["rules"] = []
    config["pricing"]["rate_cards"]["standard"]["operations"]["completion"]["charge"] = charge
    engine = PricingEngine.from_dict(config)
    result = engine.calculate(
        UsageMetrics(
            operation="completion",
            measures={"input_tokens": measure},
            dimensions={"model": "anything"},
        )
    )
    assert result.total == expected


def test_pricing_isolated_from_application_decimal_context() -> None:
    from decimal import ROUND_DOWN, localcontext

    engine = PricingEngine.from_dict(base_config())
    metrics = UsageMetrics(
        operation="completion", measures={"input_tokens": Decimal("123456789.123456")}, dimensions={"model": "other"}
    )
    with localcontext() as context:
        context.prec = 6
        context.rounding = ROUND_DOWN
        assert engine.calculate(metrics).total == Decimal("123456789.123456")

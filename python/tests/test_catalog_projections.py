from bursar import load_config_from_dict, project_public_auto_recharge_terms, project_public_operation_costs
from bursar.engine import PricingEngine


def fixture():
    return load_config_from_dict(
        {
            "version": 1,
            "catalog": {"default_plan": "free"},
            "credits": {"buckets": {"purchased": {"priority": 1}}, "default_bucket": "purchased"},
            "pricing": {
                "operations": {
                    "write": {"charge": 10, "expose": "publish"},
                    "hidden": {"charge": 7},
                    "variable": {"measures": {"tokens": "token"}, "charge": "tokens * 2", "expose": True},
                }
            },
            "plans": {
                "free": {"display_name": "Free", "allowed_operations": "all"},
                "restricted": {"display_name": "Restricted", "allowed_operations": "none"},
            },
            "commerce": {
                "providers": {"stripe": {"type": "stripe"}},
                "offers": {
                    "pack": {
                        "type": "topup",
                        "display_name": "Pack",
                        "bucket": "purchased",
                        "credits_per_unit": "12345678901234.123456",
                        "quantity": {"maximum": 3},
                        "price": {"amount_minor": 250, "currency": "USD"},
                        "providers": {"stripe": {"price_id": {"test": "secret"}}},
                        "availability": {"regions": ["US"]},
                    }
                },
                "auto_recharge": {
                    "eligible_topups": ["pack"],
                    "balance_below": {"minimum": 0, "maximum": 10, "default": 2},
                    "quantity": {"maximum": 3, "default": 2},
                    "limits": {"max_purchases": 3, "window": "month"},
                },
            },
        },
        "test",
    )


def test_public_operation_costs():
    result = project_public_operation_costs(fixture())
    assert result["free"] == {"publish": "10", "variable": None}
    assert result["restricted"] == {"publish": None, "variable": None}


def test_fixed_metrics_do_not_depend_on_exposure():
    engine = PricingEngine(fixture())
    hidden = engine._fixed_operation_metrics("free", "hidden")
    assert hidden is not None and hidden.operation == "hidden"
    assert engine._fixed_operation_metrics("restricted", "hidden") is None
    assert engine._fixed_operation_metrics("free", "variable") is None
    assert engine._fixed_operation_metrics("free", "missing") is None


def test_recharge_scope_and_decimal_precision():
    config = fixture()
    terms = project_public_auto_recharge_terms(config, provider_environment="test", providers={"stripe"}, region="US")
    assert terms is not None
    assert terms["credits"] == "24691357802468.246912"
    assert terms["amount_minor"] == 500
    assert terms["threshold_credits"] == "2"
    assert "secret" not in str(terms)
    assert (
        project_public_auto_recharge_terms(config, provider_environment="live", providers={"stripe"}, region="US")
        is None
    )
    assert (
        project_public_auto_recharge_terms(config, provider_environment="test", providers={"stripe"}, region="CA")
        is None
    )
    config.commerce.offers["pack"].price.amount_minor = 9007199254740991
    assert (
        project_public_auto_recharge_terms(config, provider_environment="test", providers={"stripe"}, region="US")
        is None
    )


def test_rate_card_defaults_and_required_dimensions():
    config = load_config_from_dict(
        {
            "version": 1,
            "catalog": {"default_plan": "free"},
            "pricing": {
                "operations": {
                    "write": {"expose": "publish", "measures": {"pages": {"unit": "page", "default": 3}}},
                    "contextual": {"expose": True, "dimensions": {"model": "string"}},
                },
                "rate_cards": {
                    "standard": {"operations": {"write": {"charge": 12}, "contextual": {"charge": 2}}},
                    "discount": {"extends": "standard", "operations": {"write": {"charge": 4}}},
                },
            },
            "plans": {
                "free": {"display_name": "Free", "allowed_operations": "all", "rate_card": "standard"},
                "pro": {"display_name": "Pro", "allowed_operations": "all", "rate_card": "discount"},
            },
        }
    )
    result = project_public_operation_costs(config)
    assert result == {"free": {"publish": "12", "contextual": None}, "pro": {"publish": "4", "contextual": None}}
    engine = PricingEngine(config)
    metrics = engine._fixed_operation_metrics("pro", "write")
    assert metrics is not None
    assert metrics.measures == {"pages": 3}
    assert engine._fixed_operation_metrics("pro", "contextual") is None

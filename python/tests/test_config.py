from decimal import Decimal

import pytest

from bursar import project_public_catalog
from bursar.config import (
    ConfigError,
    EqualMatcher,
    canonical_bursar_config_dict,
    load_config_from_dict,
    validate_catalog_rollout,
)


@pytest.mark.parametrize("policy", ["upgrade", "downgrade", "lateral", "cadence_change"])
def test_paddle_rejects_renewal_change_policies_with_actionable_message(policy):
    config = {
        "version": 1,
        "commerce": {
            "providers": {"merchant": {"type": "paddle"}},
            "subscription_changes": {policy: {"effective": "renewal", "proration": "none"}},
        },
    }
    with pytest.raises(ConfigError, match=rf"{policy}.*Paddle provider 'merchant'.*effective: immediate"):
        load_config_from_dict(config)
    config["commerce"]["subscription_changes"][policy]["effective"] = "immediate"
    load_config_from_dict(config)
    config["commerce"]["providers"]["merchant"]["type"] = "stripe"
    config["commerce"]["subscription_changes"][policy]["effective"] = "renewal"
    load_config_from_dict(config)


@pytest.mark.parametrize(("provider", "deferred"), [("stripe", True), ("dodo", True), ("paddle", False)])
def test_default_change_policies_fit_the_provider(provider, deferred):
    changes = canonical_bursar_config_dict(
        {
            "version": 1,
            "catalog": {"default_plan": "pro"},
            "plans": {"pro": {"display_name": "Pro"}},
            "commerce": {
                "providers": {"merchant": {"type": provider}},
                "offers": {
                    "monthly": {
                        "type": "subscription",
                        "display_name": "Monthly",
                        "plan": "pro",
                        "billing_interval": "month",
                        "price": {"amount_minor": 1000, "currency": "USD"},
                        "providers": {
                            "merchant": {"product_id" if provider == "dodo" else "price_id": "monthly_reference"}
                        },
                    }
                },
            },
        }
    )["commerce"]["subscription_changes"]
    at_once = {"effective": "immediate", "proration": "prorated", "payment_failure": "prevent_change"}
    at_renewal = {"effective": "renewal", "proration": "none", "payment_failure": "prevent_change"}
    assert changes["upgrade"] == changes["lateral"] == at_once
    assert changes["downgrade"] == changes["cadence_change"] == (at_renewal if deferred else at_once)


def base_config() -> dict:
    return {
        "version": 1,
        "catalog": {"default_plan": "pro"},
        "pricing": {
            "operations": {
                "completion": {
                    "measures": {
                        "input_tokens": {"unit": "token"},
                        "output_tokens": {"unit": "token"},
                    },
                    "dimensions": {"model": {"type": "string"}},
                },
                "image": {
                    "measures": {"images": {"unit": "image"}},
                    "dimensions": {},
                },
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
                                        "rate": "2.000000",
                                    },
                                }
                            ],
                            "charge": {
                                "type": "sum",
                                "components": [
                                    {
                                        "type": "per_unit",
                                        "measure": "input_tokens",
                                        "rate": "1.000000",
                                    },
                                    {
                                        "type": "per_unit",
                                        "measure": "output_tokens",
                                        "rate": "1.000000",
                                    },
                                ],
                            },
                        }
                    }
                }
            },
        },
        "credits": {
            "buckets": {
                "gifted": {
                    "priority": 10,
                    "expiry": {
                        "type": "after_grant",
                        "interval": {"unit": "day", "count": 7},
                        "timezone": "UTC",
                    },
                },
                "purchased": {"priority": 20},
            },
            "default_bucket": "purchased",
        },
        "entitlements": {
            "features": {
                "tutor_chat": {"type": "boolean", "default": False},
                "access_level": {
                    "type": "enum",
                    "values": ["basic", "full"],
                    "default": "basic",
                },
            }
        },
        "plans": {
            "pro": {
                "display_name": "Pro",
                "rank": 0,
                "rate_card": "standard",
                "allowed_operations": ["completion"],
                "features": {"tutor_chat": True, "access_level": "full"},
                "credit_allowance": {
                    "amount": "10.000000",
                    "priority": 15,
                    "window": {
                        "type": "calendar",
                        "unit": "month",
                        "timezone": "UTC",
                    },
                },
                "quotas": {
                    "token_budget": {
                        "operation": "completion",
                        "measure": "input_tokens",
                        "limit": "1000.000000",
                        "window": {
                            "type": "rolling",
                            "duration": {"unit": "day", "count": 30},
                        },
                        "enforcement": "block",
                        "emit_at_percent": [80, 100],
                    }
                },
                "credit_line": "500.000000",
                "concurrency": {"max_in_flight": 5, "operations": {"completion": 2}},
            }
        },
    }


@pytest.mark.parametrize("invalid_count", [True, "7"])
def test_config_rejects_coerced_integer_values(invalid_count: object) -> None:
    config = base_config()
    config["credits"]["buckets"]["gifted"]["expiry"]["interval"]["count"] = invalid_count

    with pytest.raises(ConfigError, match="count"):
        load_config_from_dict(config)


def test_removed_catalog_activation_is_rejected() -> None:
    config = base_config()
    config["catalog"] = {"activation": {"mode": "on_publish"}}

    with pytest.raises(ConfigError, match="activation"):
        load_config_from_dict(config)


def test_accepts_typed_catalog() -> None:
    config = load_config_from_dict(base_config())
    assert config.pricing is not None
    assert config.plans["pro"].credit_allowance is not None
    assert config.plans["pro"].credit_allowance.amount == Decimal("10")
    assert config.plans["pro"].credit_allowance.priority == 15
    assert config.plans["pro"].evolution is not None
    assert config.plans["pro"].evolution.default_rollout == "immediate"


def test_plans_require_an_explicit_signup_default() -> None:
    data = base_config()
    data.pop("catalog")

    with pytest.raises(ConfigError, match=r"catalog\.default_plan is required"):
        load_config_from_dict(data)


def test_plan_rank_has_an_authoring_default() -> None:
    data = base_config()
    data["plans"]["pro"].pop("rank")

    config = load_config_from_dict(data)

    assert config.plans["pro"].rank == 0


def test_fixed_accounting_is_not_user_configurable() -> None:
    data = base_config()
    data["credits"]["accounting"] = {"unit": "credit", "scale": 6, "rounding": "half_up"}

    with pytest.raises(ConfigError, match="accounting"):
        load_config_from_dict(data)


def test_fixed_expiry_round_trips_an_offset_timestamp() -> None:
    config = base_config()
    expiry = {"type": "fixed_at", "at": "2030-01-01T00:00:00+05:30"}
    config["credits"]["buckets"]["gifted"]["expiry"] = expiry
    parsed = load_config_from_dict(config)
    assert canonical_bursar_config_dict(parsed)["credits"]["buckets"]["gifted"]["expiry"] == expiry


@pytest.mark.parametrize("at", ["2030-01-01T00:00:00", "not-a-date", "1700000000", 1700000000])
def test_fixed_expiry_requires_an_offset_timestamp(at: object) -> None:
    config = base_config()
    config["credits"]["buckets"]["gifted"]["expiry"] = {"type": "fixed_at", "at": at}
    with pytest.raises(ConfigError):
        load_config_from_dict(config)


def test_canonicalizes_credit_decimals_without_losing_precision() -> None:
    canonical = canonical_bursar_config_dict(base_config())
    assert canonical["plans"]["pro"]["credit_line"] == "500"
    assert canonical["plans"]["pro"]["credit_allowance"]["amount"] == "10"


def test_past_due_grace_has_positive_canonical_default() -> None:
    config = base_config()
    assert canonical_bursar_config_dict(config)["catalog"]["past_due_grace"] == {"unit": "day", "count": 7}
    config["catalog"]["past_due_grace"] = {"unit": "hour", "count": 3}
    assert canonical_bursar_config_dict(config)["catalog"]["past_due_grace"] == {"unit": "hour", "count": 3}
    config["catalog"]["past_due_grace"]["count"] = 0
    with pytest.raises(ConfigError):
        load_config_from_dict(config)


def test_canonicalizer_accepts_an_already_validated_config() -> None:
    parsed = load_config_from_dict(base_config())

    assert canonical_bursar_config_dict(parsed) == canonical_bursar_config_dict(base_config())


def test_rate_cards_may_be_partial_for_unused_operations() -> None:
    config = load_config_from_dict(base_config())
    assert config.pricing is not None
    assert "image" not in config.pricing.rate_cards["standard"].operations


def test_enabled_operation_requires_pricing() -> None:
    data = base_config()
    data["plans"]["pro"]["allowed_operations"].append("image")
    with pytest.raises(ConfigError, match="without pricing"):
        load_config_from_dict(data)


def test_charge_measure_must_exist() -> None:
    data = base_config()
    data["pricing"]["rate_cards"]["standard"]["operations"]["completion"]["charge"] = {
        "type": "per_unit",
        "measure": "typo_tokens",
        "rate": "1.000000",
    }
    with pytest.raises(ConfigError, match="undeclared measures"):
        load_config_from_dict(data)


def test_feature_values_are_typed_and_referenced() -> None:
    data = base_config()
    data["plans"]["pro"]["features"]["access_level"] = "enterprise"
    with pytest.raises(ConfigError, match="must be one of"):
        load_config_from_dict(data)


def test_feature_values_enforce_declared_types_and_constraints() -> None:
    data = base_config()
    data["entitlements"]["features"].update(
        {
            "agent_limit": {
                "type": "integer",
                "default": 1,
                "minimum": 1,
                "maximum": 10,
            },
            "support_tier": {
                "type": "string",
                "default": "standard",
                "pattern": "^(standard|priority)$",
            },
        }
    )
    data["plans"]["pro"]["features"].update(
        {
            "tutor_chat": "yes",
            "agent_limit": 99,
            "support_tier": "unknown",
        }
    )

    with pytest.raises(ConfigError, match=r"tutor_chat.*boolean"):
        load_config_from_dict(data)

    data["plans"]["pro"]["features"]["tutor_chat"] = True
    with pytest.raises(ConfigError, match=r"agent_limit.*maximum"):
        load_config_from_dict(data)

    data["plans"]["pro"]["features"]["agent_limit"] = 5
    with pytest.raises(ConfigError, match=r"support_tier.*pattern"):
        load_config_from_dict(data)


def test_quota_references_declared_operation_measure() -> None:
    data = base_config()
    data["plans"]["pro"]["quotas"]["token_budget"]["measure"] = "calls"
    with pytest.raises(ConfigError, match="unknown measure"):
        load_config_from_dict(data)


def test_credit_line_does_not_require_overdraft_bucket() -> None:
    config = load_config_from_dict(base_config())
    assert config.plans["pro"].credit_line == Decimal("500")


def test_duplicate_bucket_priorities_are_rejected() -> None:
    data = base_config()
    data["credits"]["buckets"]["purchased"]["priority"] = 10
    with pytest.raises(ConfigError, match="priorities"):
        load_config_from_dict(data)


def test_allowance_priority_may_equal_a_bucket() -> None:
    data = base_config()
    data["plans"]["pro"]["credit_allowance"]["priority"] = 10
    allowance = load_config_from_dict(data).plans["pro"].credit_allowance
    assert allowance is not None and allowance.priority == 10


def test_allowance_priority_defaults_to_zero() -> None:
    data = base_config()
    del data["plans"]["pro"]["credit_allowance"]["priority"]
    allowance = load_config_from_dict(data).plans["pro"].credit_allowance
    assert allowance is not None and allowance.priority == 0


def test_default_bucket_and_plan_policy_references_are_validated() -> None:
    data = base_config()
    data["credits"]["default_bucket"] = "typo"
    with pytest.raises(ConfigError, match="default_bucket"):
        load_config_from_dict(data)

    data = base_config()
    data["plans"]["pro"]["credit_policy"] = "typo"
    with pytest.raises(ConfigError, match="credit_policy"):
        load_config_from_dict(data)

    data = base_config()
    data["plans"]["pro"]["admission_policy"] = "typo"
    with pytest.raises(ConfigError, match="admission_policy"):
        load_config_from_dict(data)


def test_credit_allowance_requires_a_default_bucket() -> None:
    data = base_config()
    data["credits"].pop("default_bucket")
    with pytest.raises(ConfigError, match=r"credit_allowance requires credits\.default_bucket"):
        load_config_from_dict(data)


def test_matcher_operator_must_match_dimension_type() -> None:
    data = base_config()
    data["pricing"]["rate_cards"]["standard"]["operations"]["completion"]["rules"][0]["when"]["model"] = {
        "op": "range",
        "gte": "1",
    }
    with pytest.raises(ConfigError, match="range matcher requires a number dimension"):
        load_config_from_dict(data)


def test_numeric_matcher_decimal_strings_are_normalized() -> None:
    data = base_config()
    data["pricing"]["operations"]["completion"]["dimensions"]["model"]["type"] = "number"
    data["pricing"]["rate_cards"]["standard"]["operations"]["completion"]["rules"][0]["when"]["model"] = {
        "op": "eq",
        "value": "1.5",
    }

    config = load_config_from_dict(data)
    pricing = config.pricing
    assert pricing is not None
    rate_cards = pricing.rate_cards
    assert rate_cards is not None
    matcher = rate_cards["standard"].operations["completion"].rules[0].when["model"]

    assert isinstance(matcher, EqualMatcher)
    assert matcher.value == Decimal("1.5")


def test_provider_references_are_declared_and_compatible() -> None:
    data = base_config()
    data["commerce"] = {
        "providers": {"stripe": {"type": "stripe"}},
        "offers": {
            "pro_monthly": {
                "type": "subscription",
                "display_name": "Pro monthly",
                "price": {"amount_minor": 1200, "currency": "USD"},
                "providers": {
                    "stripe": {
                        "type": "dodo_product",
                        "product_id": "product_wrong_provider",
                    }
                },
                "plan": "pro",
                "billing_interval": {"unit": "month"},
            }
        },
    }

    with pytest.raises(ConfigError, match="incompatible provider reference"):
        load_config_from_dict(data)


def test_subscription_defaults_to_next_renewal_and_uses_typed_provider_ref() -> None:
    data = base_config()
    data["commerce"] = {
        "providers": {"stripe": {"type": "stripe"}},
        "offers": {
            "pro_monthly": {
                "type": "subscription",
                "display_name": "Pro monthly",
                "price": {
                    "amount_minor": 1200,
                    "currency": "USD",
                    "tax_behavior": "exclusive",
                },
                "providers": {"stripe": {"type": "stripe_price", "price_id": "price_pro_monthly"}},
                "plan": "pro",
                "billing_interval": {"unit": "month"},
            }
        },
    }
    config = load_config_from_dict(data)
    assert config.plans["pro"].evolution is not None
    assert config.plans["pro"].evolution.default_rollout == "next_renewal"


def test_plan_evolution_accepts_new_assignments_only() -> None:
    data = base_config()
    data["plans"]["pro"]["evolution"] = {"default_rollout": "new_assignments_only"}

    config = load_config_from_dict(data)

    assert config.plans["pro"].evolution is not None
    assert config.plans["pro"].evolution.default_rollout == "new_assignments_only"


def test_next_renewal_evolution_allows_free_plan() -> None:
    data = base_config()
    data["plans"]["pro"]["evolution"] = {"default_rollout": "next_renewal"}
    assert load_config_from_dict(data).plans["pro"].evolution.default_rollout == "next_renewal"


def test_catalog_rollout_is_strict_and_validated_against_target_config() -> None:
    config = load_config_from_dict(base_config())
    assert validate_catalog_rollout(config, {"pro": "next_renewal"}) == {"pro": "next_renewal"}
    with pytest.raises(ConfigError, match="unknown plan"):
        validate_catalog_rollout(config, {"enterprise": "immediate"})
    with pytest.raises(ConfigError, match="unknown strategy"):
        validate_catalog_rollout(config, {"pro": "invalid"})


def test_public_catalog_preserves_prices_without_provider_identifiers() -> None:
    data = base_config()
    data["catalog"] = {"default_plan": "pro"}
    data["credits"]["display"] = {"currency": "USD", "units_per_major": "1000"}
    data["entitlements"]["features"]["support"] = {"type": "boolean", "default": True}
    data["plans"]["pro"]["rank"] = 3
    data["commerce"] = {
        "providers": {"stripe": {"type": "stripe"}},
        "offers": {
            "pro_monthly": {
                "type": "subscription",
                "display_name": "Pro monthly",
                "price": {
                    "amount_minor": 1200,
                    "currency": "USD",
                    "tax_behavior": "exclusive",
                },
                "providers": {
                    "stripe": {
                        "type": "stripe_price",
                        "price_id": "price_secret_pro_monthly",
                    }
                },
                "plan": "pro",
                "billing_interval": {"unit": "month"},
                "trial": {"unit": "day", "count": 7},
                "availability": {"starts_at": "2030-01-01T00:00:00Z", "regions": ["US"]},
            }
        },
    }

    public = project_public_catalog(load_config_from_dict(data))

    assert public["default_plan"] == "pro"
    assert public["credit_display"] == {"currency": "USD", "units_per_major": "1000"}
    allowance = public["plans"][0].get("allowance")
    assert allowance is not None
    assert allowance["priority"] == 15
    assert public["plans"][0]["rank"] == 3
    assert public["plans"][0]["features"]["support"] is True
    offer = public["plans"][0]["offers"][0]
    assert offer["price"]["amount_minor"] == 1200
    assert offer.get("trial") == {"unit": "day", "count": 7}
    assert offer.get("availability") == {"starts_at": "2030-01-01T00:00:00+00:00", "regions": ["US"]}
    assert "price_secret_pro_monthly" not in str(public)


def test_null_rate_card_matches_omitted_default() -> None:
    from bursar.config import canonical_bursar_config_dict

    base = {
        "version": 1,
        "catalog": {"default_plan": "free"},
        "plans": {"free": {"display_name": "Free"}},
        "pricing": {
            "operations": {"report": {"charge": {"type": "flat", "amount": "2"}}},
            "rate_cards": {"custom": {"operations": {}}},
        },
    }
    omitted = canonical_bursar_config_dict(base)
    explicit = canonical_bursar_config_dict({**base, "plans": {"free": {"display_name": "Free", "rate_card": None}}})
    assert omitted == explicit
    assert omitted["plans"]["free"]["rate_card"] == "standard"


@pytest.mark.parametrize("scope,maximum", [("event", 1), ("subject", 2)])
def test_account_created_grants_are_once_per_subject(scope: str, maximum: int) -> None:
    data = base_config()
    program = {
        "trigger": "account_created",
        "awards": [{"amount": "5", "bucket": "gifted"}],
        "idempotency_scope": scope,
        "max_awards_per_subject": maximum,
    }
    data["credits"]["grant_programs"] = {"signup": program}
    with pytest.raises(ConfigError, match="account_created requires subject scope"):
        load_config_from_dict(data)
    program["trigger"] = "referral_completed"
    load_config_from_dict(data)


def test_concurrency_shorthand_canonical_round_trip() -> None:
    config = base_config()
    config["plans"]["pro"]["concurrency"] = 6
    canonical = canonical_bursar_config_dict(config)
    assert canonical["plans"]["pro"]["concurrency"] == {"max_in_flight": 6, "operations": {}}
    assert canonical_bursar_config_dict(canonical) == canonical


def test_concurrency_references_known_operation() -> None:
    config = base_config()
    config["plans"]["pro"]["concurrency"]["operations"]["missing"] = 1
    with pytest.raises(ConfigError, match=r"plans\.pro.*missing"):
        load_config_from_dict(config)


@pytest.mark.parametrize("value", [0, -1, 2147483648, True])
def test_concurrency_limits_are_int4_positive(value: object) -> None:
    config = base_config()
    config["plans"]["pro"]["concurrency"] = {"operations": {"completion": value}}
    with pytest.raises(ConfigError):
        load_config_from_dict(config)

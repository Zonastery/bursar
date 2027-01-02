from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bursar import load_config_from_dict
from bursar.credits.entitlement_service import EntitlementService
from bursar.engine import PricingEngine


def setup_service():
    old = {
        "version": 1,
        "catalog": {"default_plan": "pro"},
        "pricing": {"operations": {"write": {"charge": "2.5"}}},
        "entitlements": {"features": {"slots": {"type": "integer", "default": 2}}},
        "plans": {"pro": {"display_name": "Pro", "allowed_operations": "all"}},
    }
    active = {
        **old,
        "pricing": {"operations": {"write": {"charge": 9, "expose": "publish"}, "new": {"charge": 1, "expose": True}}},
        "entitlements": {
            "features": {"slots": {"type": "integer", "default": 9, "expose": {"as": "books", "kind": "capacity"}}}
        },
    }
    assigned = PricingEngine(load_config_from_dict(old))
    current = PricingEngine(load_config_from_dict(active))
    plan = SimpleNamespace(
        plan_key="pro", plan_id="plan", rate_card="standard", entitlements={"slots": SimpleNamespace(value=2)}
    )
    store = SimpleNamespace(
        preview_operations=Mock(
            side_effect=lambda user, requests, plan, version: [
                {"request_index": i, "error_code": None, "spendable": Decimal(10)} for i in range(len(requests))
            ]
        ),
        get_quota_state=Mock(return_value=[]),
    )
    credits = SimpleNamespace(
        _pricing_snapshot=lambda user: (plan, assigned, 1),
        catalog=SimpleNamespace(_snapshot=lambda: (current, 2)),
        _store=store,
        _with_fresh_quote=lambda fn: fn(),
    )
    return EntitlementService(credits), store


def test_active_catalog_preserves_assigned_policy_and_denies_unknown():
    service, store = setup_service()
    assert service.snapshot("user")["features"] == {}
    counter = Mock(return_value=1)
    snapshot = service.snapshot("user", exposure_catalog="active", counters={"slots": counter})
    assert snapshot["features"]["publish"]["cost"] == "2.5"
    assert snapshot["features"]["books"]["limit"] == 2
    assert snapshot["features"]["new"]["reason"] == "not_entitled"
    assert service.repeated_use("user", "publish", exposure_catalog="active")(4) == "insufficient_credits"
    assert service.repeated_use("user", "new", exposure_catalog="active")(0) == "not_entitled"
    counter.assert_called_once_with("user")
    assert store.preview_operations.called


def test_errors_on_missing_counter_and_unknown_feature():
    service, _ = setup_service()
    with pytest.raises(Exception, match="Missing capacity"):
        service.snapshot("user", exposure_catalog="active")
    with pytest.raises(Exception, match="Unknown public"):
        service.check("user", "absent", exposure_catalog="active")


def test_quota_concurrency_and_repeated_offsets():
    service, store = setup_service()
    store.get_quota_state.return_value = [
        SimpleNamespace(
            operation="write",
            measure="jobs",
            enforcement="block",
            remaining=Decimal("2"),
            limit=Decimal("3"),
            window_end="2027-01-31",
        )
    ]
    access = service.check("user", "publish", exposure_catalog="active")
    assert access["remaining"] == "2"
    assert service.repeated_use("user", "publish", exposure_catalog="active")(2) == "quota_exceeded"
    store.preview_operations.side_effect = lambda user, requests, plan, version: [
        {"request_index": i, "error_code": "concurrency_limit", "spendable": Decimal(10)} for i in range(len(requests))
    ]
    assert service.check("user", "publish", exposure_catalog="active")["reason"] == "concurrency_limit"
    assert service.repeated_use("user", "publish", exposure_catalog="active")(0) == "concurrency_limit"


def test_rejects_invalid_counter_values():
    service, _ = setup_service()
    for bad in [-1, True, 1.5, 9007199254740992]:
        with pytest.raises(ValueError, match="safe integer"):
            service.snapshot("user", exposure_catalog="active", counters={"slots": lambda _, value=bad: value})
    with pytest.raises(ValueError, match="offset"):
        service.repeated_use("user", "publish", exposure_catalog="active")(-1)


def test_incompatible_capacity_does_not_read_counter():
    service, _ = setup_service()
    assigned = service._credits._pricing_snapshot("user")[1]
    assigned._config.entitlements.features.pop("slots")
    counter = Mock(side_effect=AssertionError("must not call"))
    books = service.check("user", "books", exposure_catalog="active", counters={"slots": counter})
    assert books == {
        "allowed": False,
        "reason": "capacity_exceeded",
        "current": 0,
        "limit": 0,
        "remaining": 0,
        "resets_at": None,
    }
    counter.assert_not_called()


@pytest.mark.integration
def test_active_exposures_in_postgres(pg_database_url):
    from uuid import uuid4

    from bursar import Bursar
    from bursar.credits.postgres.store import PostgresStore
    from tests.conftest import TEST_TENANT_ID

    old = {
        "version": 1,
        "catalog": {"default_plan": "pro"},
        "credits": {"default_bucket": "paid", "buckets": {"paid": {"priority": 1}}},
        "pricing": {"operations": {"write": {"charge": "2.5"}}},
        "entitlements": {"features": {"slots": {"type": "integer", "default": 2}}},
        "plans": {
            "pro": {
                "display_name": "Pro",
                "allowed_operations": "all",
                "quotas": {"write": {"limit": 3, "window": "month"}},
            }
        },
    }
    active = {
        **old,
        "pricing": {"operations": {"write": {"charge": 9, "expose": "publish"}, "new": {"charge": 1, "expose": True}}},
        "entitlements": {
            "features": {"slots": {"type": "integer", "default": 9, "expose": {"as": "books", "kind": "capacity"}}}
        },
    }
    with PostgresStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as store:
        bursar = Bursar(credit_store=store)
        bursar.catalog.publish_and_activate(old)
        user = str(uuid4())
        bursar.credits.set_user_plan(user, "pro")
        bursar.credits.add_credits(user, Decimal(10), idempotency_key="fund")
        bursar.catalog.set_revision_pin(user, True)
        bursar.catalog.publish_and_activate(active)
        assert bursar.entitlements.snapshot(user)["features"] == {}
        result = bursar.entitlements.snapshot(user, exposure_catalog="active", counters={"slots": lambda _: 1})
        assert result["features"]["publish"]["cost"] == "2.5"
        assert result["features"]["publish"]["remaining"] == "3"
        assert result["features"]["books"]["limit"] == 2
        assert result["features"]["new"]["reason"] == "not_entitled"
        assert bursar.entitlements.repeated_use(user, "publish", exposure_catalog="active")(3) == "quota_exceeded"

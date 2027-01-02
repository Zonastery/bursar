from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bursar import load_config_from_dict
from bursar.credits.entitlement_service import EntitlementService
from bursar.credits.service import CreditsService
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
    credits.get_quota_state = store.get_quota_state
    credits._non_negative_amount = CreditsService._non_negative_amount
    credits._preview_for_plan = lambda *args: CreditsService._preview_for_plan(credits, *args)
    return EntitlementService(credits), store


def test_active_catalog_preserves_assigned_policy_and_denies_unknown():
    service, store = setup_service()
    counter = Mock(return_value=1)
    snapshot = service.snapshot("user", counters={"slots": counter})
    assert snapshot["features"]["publish"]["cost"] == "2.5"
    assert snapshot["features"]["books"]["limit"] == 2
    assert snapshot["features"]["new"]["reason"] == "not_entitled"
    assert service.repeated_use("user", "publish")(4) == "insufficient_credits"
    assert service.repeated_use("user", "new")(0) == "not_entitled"
    counter.assert_called_once_with("user")
    assert store.preview_operations.called


def test_errors_on_missing_counter_and_unknown_feature():
    service, _ = setup_service()
    with pytest.raises(Exception, match="Missing capacity"):
        service.snapshot("user")
    with pytest.raises(Exception, match="Unknown public"):
        service.check("user", "absent")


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
    access = service.check("user", "publish")
    assert access["remaining"] == "2"
    assert service.repeated_use("user", "publish")(2) == "quota_exceeded"
    store.preview_operations.side_effect = lambda user, requests, plan, version: [
        {"request_index": i, "error_code": "concurrency_limit", "spendable": Decimal(10)} for i in range(len(requests))
    ]
    assert service.check("user", "publish")["reason"] == "concurrency_limit"
    assert service.repeated_use("user", "publish")(0) == "concurrency_limit"


def test_rejects_invalid_counter_values():
    service, _ = setup_service()
    for bad in [-1, True, 1.5, 9007199254740992]:
        with pytest.raises(ValueError, match="safe integer"):
            service.snapshot("user", counters={"slots": lambda _, value=bad: value})
    with pytest.raises(ValueError, match="offset"):
        service.repeated_use("user", "publish")(-1)


def test_incompatible_capacity_does_not_read_counter():
    service, _ = setup_service()
    assigned = service._credits._pricing_snapshot("user")[1]
    assigned._config.entitlements.features.pop("slots")
    counter = Mock(side_effect=AssertionError("must not call"))
    books = service.check("user", "books", counters={"slots": counter})
    assert books == {
        "allowed": False,
        "reason": "capacity_exceeded",
        "current": 0,
        "limit": 0,
        "remaining": 0,
        "resets_at": None,
    }
    counter.assert_not_called()


def test_shared_preview_orders_rows_and_rejects_duplicate_indices():
    from bursar.credits.service_types import CanAffordRequest
    from bursar.errors import StoreError

    service, store = setup_service()
    plan, engine, version = service._credits._pricing_snapshot("user")
    requests = [CanAffordRequest(estimate=Decimal(2)), CanAffordRequest(estimate=Decimal(7))]
    store.preview_operations.return_value = [
        {"request_index": 1, "error_code": "insufficient_credits", "spendable": Decimal(5)},
        {"request_index": 0, "error_code": None, "spendable": Decimal(5)},
    ]
    store.preview_operations.side_effect = None
    rows = service._credits._preview_for_plan("user", requests, plan, engine, version)
    assert [(row.cost, row.reason) for row in rows] == [(Decimal(2), None), (Decimal(7), "insufficient_credits")]
    store.preview_operations.return_value[1]["request_index"] = 1
    with pytest.raises(StoreError, match="unexpected set of rows"):
        service._credits._preview_for_plan("user", requests, plan, engine, version)


def test_snapshot_batches_and_orders_more_than_one_hundred_operations():
    service, store = setup_service()
    operations = {f"op_{i}": {"charge": str(i + 1), "expose": True} for i in range(101)}
    config = {
        "version": 1,
        "catalog": {"default_plan": "pro"},
        "pricing": {"operations": operations},
        "plans": {"pro": {"display_name": "Pro", "allowed_operations": "all"}},
    }
    engine = PricingEngine(load_config_from_dict(config))
    plan = service._credits._pricing_snapshot("user")[0]
    service._credits._pricing_snapshot = lambda _: (plan, engine, 1)
    service._credits.catalog._snapshot = lambda: (engine, 1)

    def reversed_rows(user, requests, plan_id, version):
        return [
            {
                "request_index": i,
                "error_code": "insufficient_credits" if requests[i]["operation"] == "op_100" else None,
                "spendable": Decimal(50),
            }
            for i in reversed(range(len(requests)))
        ]

    store.preview_operations.side_effect = reversed_rows
    result = service.snapshot("user")
    assert len(result["features"]) == 101
    assert result["features"]["op_0"]["cost"] == "1"
    assert result["features"]["op_99"]["cost"] == "100"
    assert result["features"]["op_100"]["cost"] == "101"
    assert result["features"]["op_100"]["reason"] == "insufficient_credits"
    assert [len(call.args[1]) for call in store.preview_operations.call_args_list] == [100, 1]


@pytest.mark.integration
def test_active_exposures_in_postgres(pg_database_url, monkeypatch):
    from uuid import uuid4

    from bursar import Bursar
    from bursar.credits.postgres.store import PostgresStore
    from tests.conftest import TEST_TENANT_ID

    old = {
        "version": 1,
        "catalog": {"default_plan": "pro"},
        "credits": {"default_bucket": "paid", "buckets": {"paid": {"priority": 1}}},
        "pricing": {"operations": {"write": {"charge": "2.5", "measures": {"jobs": {"unit": "job", "default": "2"}}}}},
        "entitlements": {
            "features": {
                "slots": {"type": "integer", "default": 2},
                "mobile": {"type": "boolean", "default": False},
                "switched": {"type": "boolean", "default": True},
            }
        },
        "plans": {
            "pro": {
                "display_name": "Pro",
                "allowed_operations": "all",
                "quotas": {"write": {"limit": 5, "window": "month"}},
                "concurrency": {"max_in_flight": 1},
            }
        },
    }
    active = {
        **old,
        "pricing": {
            "operations": {
                "write": {"charge": 9, "expose": "publish", "measures": {"jobs": {"unit": "job", "default": "1"}}},
                "new": {"charge": 1, "expose": True},
            }
        },
        "entitlements": {
            "features": {
                "slots": {"type": "integer", "default": 9, "expose": {"as": "books", "kind": "capacity"}},
                "mobile": {"type": "boolean", "default": True, "expose": "mobile_access"},
                "missing": {"type": "boolean", "default": True, "expose": True},
                "switched": {"type": "integer", "default": 2, "expose": {"as": "changed", "kind": "capacity"}},
            }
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
        counter = Mock(side_effect=AssertionError("unrelated counter read"))
        result = bursar.entitlements.snapshot(user, counters={"slots": lambda _: 1, "switched": counter})
        counter.assert_not_called()
        assert result["features"]["changed"]["limit"] == 0
        assert result["features"]["publish"]["cost"] == "2.5"
        assert result["features"]["publish"]["remaining"] == "5"
        assert result["features"]["books"]["limit"] == 2
        assert result["features"]["new"]["reason"] == "not_entitled"
        assert bursar.entitlements.repeated_use(user, "publish")(2) == "quota_exceeded"
        assert result["features"]["mobile_access"]["allowed"] is False
        assert result["features"]["missing"]["reason"] == "not_entitled"
        assert bursar.entitlements.repeated_use(user, "new")(0) == "not_entitled"
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda _: bursar.entitlements.check(user, "publish"), range(8)))
        assert all(item["allowed"] and item["cost"] == "2.5" for item in outcomes)
        lease = bursar.credits.hold_job(user, "write", job_key="hold")
        assert lease.error is None
        assert bursar.entitlements.check(user, "publish")["reason"] == "concurrency_limit"
        bursar.credits.release_job(user, "hold")
        from bursar.errors import ConfigError, StoreError

        original = store.preview_operations
        calls = []

        def stale_once(*args):
            calls.append(args)
            if len(calls) == 1:
                active["pricing"]["operations"]["write"]["expose"] = "renamed"
                active["entitlements"]["features"]["mobile"]["expose"] = False
                bursar.catalog.publish_and_activate(active)
                raise StoreError("stale", details={"sql_state": "PZ003"})
            return original(*args)

        monkeypatch.setattr(store, "preview_operations", stale_once)
        refreshed = bursar.entitlements.snapshot(user, counters={"slots": lambda _: 1})
        assert len(calls) == 2
        assert refreshed["features"]["renamed"]["cost"] == "2.5"
        assert "publish" not in refreshed["features"] and "mobile_access" not in refreshed["features"]
        with pytest.raises(ConfigError, match="Unknown public"):
            bursar.entitlements.check(user, "publish")

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from bursar.credits.service import CreditsService
from bursar.credits.service_types import (
    CreditsServiceOptions,
    GrantSubscriptionCycleOptions,
    LowBalanceConfig,
    ReserveOptions,
)
from bursar.engine import PricingEngine
from bursar.errors import (
    CapReachedError,
    IdempotencyConflictError,
    InsufficientCreditsError,
    LeaseNotFoundError,
    OperationNotAllowedError,
    StoreError,
)
from bursar.metrics import UsageMetrics

CONFIG = {
    "version": 1,
    "pricing": {
        "operations": {
            "completion": {
                "measures": {"tokens": {"unit": "token"}},
                "dimensions": {},
            }
        },
        "rate_cards": {
            "standard": {
                "operations": {
                    "completion": {
                        "rules": [],
                        "unmatched": {
                            "action": "charge",
                            "charge": {"type": "flat", "amount": "1"},
                        },
                    }
                }
            }
        },
    },
    "credits": {
        "buckets": {"default": {"priority": 1, "expiry": {"type": "never"}}},
        "default_bucket": "default",
    },
}


def _service(store: object) -> CreditsService:
    return CreditsService(store=cast(Any, store))


def test_service_options_reject_unsafe_financial_and_concurrency_values() -> None:
    with pytest.raises(ValueError, match="max_concurrent"):
        CreditsServiceOptions(max_concurrent=0)
    with pytest.raises(ValueError, match="overdraft_floor"):
        CreditsServiceOptions(overdraft_floor=Decimal("Infinity"))
    with pytest.raises(ValueError, match="overdraft_floor"):
        CreditsServiceOptions(overdraft_floor=cast(Any, -0.1))
    with pytest.raises(ValueError, match="overdraft_floor"):
        CreditsServiceOptions(overdraft_floor=cast(Any, False))
    with pytest.raises(ValueError, match="thresholds"):
        LowBalanceConfig(thresholds=[Decimal("-0.01")])
    with pytest.raises(ValueError, match="threshold"):
        LowBalanceConfig(thresholds=cast(Any, [0.1]))

    options = CreditsServiceOptions(
        overdraft_floor="-10.25",
        low_balance=LowBalanceConfig(thresholds=[10, "2.5"]),
    )
    assert options.overdraft_floor == Decimal("-10.25")
    assert options.low_balance is not None
    assert options.low_balance.thresholds == [Decimal("10"), Decimal("2.5")]


def test_string_feature_default_must_match_pattern() -> None:
    from bursar.config.types import StringFeature

    assert StringFeature(type="string", default="gpt-4", pattern="^gpt-").default == "gpt-4"
    with pytest.raises(ValueError, match="default does not match pattern"):
        StringFeature(type="string", default="other", pattern="^gpt-")


def test_constructor_is_a_valid_pricing_operation() -> None:
    from copy import deepcopy

    config = deepcopy(CONFIG)
    pricing = config["pricing"]
    pricing["operations"]["constructor"] = pricing["operations"].pop("completion")
    operations = pricing["rate_cards"]["standard"]["operations"]
    operations["constructor"] = operations.pop("completion")
    result = PricingEngine.from_dict(config).calculate(UsageMetrics(operation="constructor", measures={"tokens": 1}))
    assert result.total == 1


def test_catalog_is_installed_only_after_publication_succeeds() -> None:
    original = PricingEngine.from_dict(CONFIG)
    store = SimpleNamespace(publish_and_activate_catalog=MagicMock(return_value="revision-2"))
    credits = CreditsService(store=cast(Any, store), engine=original)

    assert credits.publish_and_activate_catalog(CONFIG, "release-2") == "revision-2"
    assert credits.pricing_engine is not original


def test_catalog_publication_failure_keeps_the_committed_engine() -> None:
    original = PricingEngine.from_dict(CONFIG)
    store = SimpleNamespace(publish_and_activate_catalog=MagicMock(side_effect=RuntimeError("write failed")))
    credits = CreditsService(store=cast(Any, store), engine=original)

    with pytest.raises(RuntimeError, match="write failed"):
        credits.publish_and_activate_catalog(CONFIG)

    assert credits.pricing_engine is original


def test_catalog_activation_reload_failure_discards_old_engine() -> None:
    store = SimpleNamespace(
        activate_catalog_revision=MagicMock(return_value="revision-2"),
        get_active_catalog=MagicMock(side_effect=RuntimeError("read failed")),
    )
    credits = CreditsService(store=cast(Any, store), engine=PricingEngine.from_dict(CONFIG))
    with pytest.raises(RuntimeError, match="read failed"):
        credits.activate_catalog_revision(2)
    assert credits.pricing_engine is None


@pytest.mark.parametrize(
    "invoke",
    [
        lambda credits: credits.add_credits("user-1", -1, idempotency_key="invalid:add"),
        lambda credits: credits.deduct_credits("user-1", -1, idempotency_key="invalid:deduct"),
        lambda credits: credits.grant_subscription_cycle(
            "user-1",
            0,
            GrantSubscriptionCycleOptions(idempotency_key="invalid:cycle"),
        ),
        lambda credits: credits.refund_credits("entry-1", amount=0, idempotency_key="invalid:refund"),
    ],
)
def test_invalid_public_amounts_are_rejected_before_store_call(invoke: Any) -> None:
    store = SimpleNamespace(add_credits=MagicMock(), refund_credits=MagicMock())
    credits = _service(store)

    with pytest.raises(ValueError, match="finite and greater than zero"):
        invoke(credits)

    store.add_credits.assert_not_called()
    store.refund_credits.assert_not_called()


def test_negative_raw_lease_amount_is_rejected_before_admission() -> None:
    store = SimpleNamespace(
        get_user_plan=MagicMock(return_value=SimpleNamespace(plan_id=None)),
        create_lease=MagicMock(),
    )
    credits = _service(store)

    with pytest.raises(ValueError, match="finite and non-negative"):
        credits.reserve(
            "user-1",
            Decimal("-1"),
            ReserveOptions(idempotency_key="invalid:reserve"),
        )

    store.create_lease.assert_not_called()


def test_boolean_amount_is_not_treated_as_one_credit() -> None:
    store = SimpleNamespace(add_credits=MagicMock())
    credits = _service(store)

    with pytest.raises(ValueError, match="Decimal, integer, or decimal string"):
        credits.add_credits("user-1", True, idempotency_key="invalid:boolean")

    store.add_credits.assert_not_called()


@pytest.mark.parametrize(
    "idempotency_key",
    [None, "", " ", " leading", "trailing ", "x" * 256],
)
def test_replayable_mutations_require_bounded_trimmed_idempotency_keys(
    idempotency_key: Any,
) -> None:
    store = SimpleNamespace(add_credits=MagicMock())
    credits = _service(store)

    with pytest.raises(ValueError, match="trimmed non-empty string of at most 255 characters"):
        credits.add_credits("user-1", 1, idempotency_key=idempotency_key)
    with pytest.raises(ValueError, match="trimmed non-empty string of at most 255 characters"):
        ReserveOptions(idempotency_key=idempotency_key)

    store.add_credits.assert_not_called()


def test_integer_usage_inputs_are_normalized_to_decimal() -> None:
    metrics = UsageMetrics(
        operation="completion",
        measures={"calls": 1, "tokens": 42},
        dimensions={"max_results": 12},
    )

    assert metrics.measures == {"calls": Decimal(1), "tokens": Decimal(42)}
    assert metrics.dimensions == {"max_results": Decimal(12)}


def test_cycle_options_reject_relative_expiry() -> None:
    with pytest.raises(ValueError, match="ttl_days"):
        GrantSubscriptionCycleOptions.model_validate({"idempotency_key": "invoice-1", "ttl_days": 30})


def test_cycle_options_reject_implicit_plan_assignment() -> None:
    with pytest.raises(ValueError, match="plan_key"):
        GrantSubscriptionCycleOptions.model_validate({"idempotency_key": "invoice-1", "plan_key": "pro"})


def test_free_team_usage_reaches_store_with_canonical_exact_request() -> None:
    from bursar.credits.types import CreditMetadata, TeamDeductionResult

    config = __import__("copy").deepcopy(CONFIG)
    config["pricing"]["operations"]["completion"]["dimensions"] = {
        "flag": {"type": "boolean"},
        "size": {"type": "number"},
    }
    config["pricing"]["rate_cards"]["standard"]["operations"]["completion"]["unmatched"]["charge"]["amount"] = "0"
    store = SimpleNamespace(
        get_user_plan=MagicMock(return_value=SimpleNamespace(rate_card="standard", plan_id=None)),
        deduct_team=MagicMock(
            return_value=TeamDeductionResult(
                entry_id=None,
                team_id="team",
                user_id="user",
                amount=Decimal(0),
                team_balance_after=Decimal("10"),
                idempotent=False,
            )
        ),
    )
    service = _service(store)
    service._maybe_lazy_expire = MagicMock()  # type: ignore[method-assign]
    service._active_pricing = (PricingEngine.from_dict(config), None)
    service.deduct_team(
        "team",
        "user",
        UsageMetrics(
            operation="completion",
            measures={"tokens": Decimal("9007199254740993.1200")},
            dimensions={"flag": True, "size": Decimal("1.200")},
        ),
        idempotency_key="free",
        metadata=CreditMetadata(breakdownTotal="spoof"),
    )
    args = store.deduct_team.call_args.args
    assert args[2] == 0
    assert args[3].model_dump(exclude_none=True) == {
        "operation": "completion",
        "measures": {"tokens": "9007199254740993.12"},
        "dimensions": {"flag": True, "size": "1.2"},
        "breakdownTotal": "0.000000",
    }


def test_team_pricing_retries_stale_quote_with_new_assignment() -> None:
    from bursar.credits.types import TeamDeductionResult

    plans = [SimpleNamespace(plan_id="old", rate_card="standard"), SimpleNamespace(plan_id="new", rate_card="standard")]
    engine = PricingEngine.from_dict(CONFIG)
    store = SimpleNamespace(
        deduct_team=MagicMock(
            side_effect=[
                StoreError("stale", details={"sql_state": "PZ003"}),
                TeamDeductionResult(
                    entry_id="entry",
                    team_id="team",
                    user_id="user",
                    amount=Decimal(1),
                    team_balance_after=Decimal(9),
                    idempotent=False,
                ),
            ]
        ),
    )
    service = _service(store)
    service._maybe_lazy_expire = MagicMock()  # type: ignore[method-assign]
    service._pricing_snapshot = MagicMock(side_effect=[(plans[0], engine, 1), (plans[1], engine, 2)])  # type: ignore[method-assign]
    service.deduct_team(
        "team", "user", UsageMetrics(operation="completion", measures={"tokens": 1}), idempotency_key="key"
    )
    assert [call.kwargs["expected_plan_id"] for call in store.deduct_team.call_args_list] == ["old", "new"]
    assert [call.kwargs["expected_revision_no"] for call in store.deduct_team.call_args_list] == [1, 2]


def test_team_decimal_canonicalization_bounds_expansion_after_removing_insignificant_zeros() -> None:
    from bursar.credits.service import _canonical_decimal

    assert _canonical_decimal(Decimal((0, (1,) + (0,) * 17000, -17000))) == "1"
    assert _canonical_decimal(Decimal("-0E+999999")) == "0"
    with pytest.raises(ValueError, match="maximum encoded size"):
        _canonical_decimal(Decimal("1e100000"))


def test_flat_job_rebuilds_measures_after_stale_quote() -> None:
    import copy

    from bursar.credits.types import DeductionResult

    original = copy.deepcopy(CONFIG)
    original["pricing"]["operations"]["completion"]["measures"] = {"jobs": {"unit": "job"}}
    updated = copy.deepcopy(CONFIG)
    updated["pricing"]["operations"]["completion"]["measures"] = {}
    first_engine = PricingEngine.from_dict(original)
    second_engine = PricingEngine.from_dict(updated)
    plans = [SimpleNamespace(plan_id="old", rate_card="standard"), SimpleNamespace(plan_id="new", rate_card="standard")]
    result = DeductionResult(
        entry_id="entry",
        user_id="user",
        amount=Decimal(1),
        balance_after=Decimal(9),
        allowance_consumed=Decimal(0),
        idempotent=True,
    )
    store = SimpleNamespace(
        deduct_with_allowance=MagicMock(
            side_effect=[
                StoreError("stale", details={"sql_state": "PZ003"}),
                result,
            ]
        )
    )
    service = _service(store)
    service._maybe_lazy_expire = MagicMock()  # type: ignore[method-assign]
    service._pricing_snapshot = MagicMock(side_effect=[(plans[0], first_engine, 1), (plans[1], second_engine, 2)])  # type: ignore[method-assign]

    service.deduct_flat_job("user", "completion", idempotency_key="job")

    calls = store.deduct_with_allowance.call_args_list
    assert [call.kwargs["measures"] for call in calls] == [{"jobs": "1"}, {}]
    assert [call.kwargs["expected_revision_no"] for call in calls] == [1, 2]


def test_repeated_stale_quote_surfaces_retryable_typed_conflict() -> None:
    from bursar import StaleQuoteError

    service = _service(SimpleNamespace())
    action = MagicMock(side_effect=StoreError("stale", details={"sql_state": "PZ003"}))
    with pytest.raises(StaleQuoteError) as caught:
        service._with_fresh_quote(action)
    assert action.call_count == 2
    assert caught.value.retryable is True
    assert caught.value.category == "conflict"


def test_personal_deduction_sends_canonical_rated_request() -> None:
    import copy

    from bursar.credits.types import CreditMetadata, DeductionResult

    config = copy.deepcopy(CONFIG)
    config["pricing"]["operations"]["completion"]["dimensions"] = {
        "flag": {"type": "boolean"},
        "size": {"type": "number"},
    }
    result = DeductionResult(
        entry_id="entry",
        user_id="user",
        amount=Decimal(1),
        balance_after=Decimal(9),
        allowance_consumed=Decimal(0),
        idempotent=True,
    )
    store = SimpleNamespace(deduct_with_allowance=MagicMock(return_value=result))
    service = _service(store)
    service._maybe_lazy_expire = MagicMock()  # type: ignore[method-assign]
    service._pricing_snapshot = MagicMock(
        return_value=(SimpleNamespace(plan_id=None, rate_card="standard"), PricingEngine.from_dict(config), 1)
    )  # type: ignore[method-assign]
    service.deduct(
        "user",
        UsageMetrics(
            operation="completion",
            measures={"tokens": Decimal("1.2300")},
            dimensions={"flag": True, "size": Decimal("2.00")},
        ),
        idempotency_key="key",
        metadata=CreditMetadata(breakdownTotal="spoof"),
    )
    request = store.deduct_with_allowance.call_args.kwargs
    assert request["measures"] == {"tokens": "1.23"}
    assert request["dimensions"] == {"flag": True, "size": "2"}
    assert request["metadata"].model_dump(exclude_none=True) == {
        "operation": "completion",
        "measures": {"tokens": "1.23"},
        "dimensions": {"flag": True, "size": "2"},
        "breakdownTotal": "1.000000",
        "idempotency_key": "key",
    }


def test_planless_pricing_snapshot_reuses_catalog_and_refreshes_after_stale_quote() -> None:
    from bursar.credits.types import CatalogRevision

    plan = SimpleNamespace(plan_id=None, catalog_version=None, rate_card="standard")
    revisions = [
        CatalogRevision(id="one", version=1, config=CONFIG),
        CatalogRevision(id="two", version=2, config=CONFIG),
    ]
    store = SimpleNamespace(
        get_user_plan=MagicMock(return_value=plan),
        get_active_catalog=MagicMock(side_effect=revisions),
        get_catalog_revision=MagicMock(),
    )
    service = CreditsService(store=cast(Any, store), options=CreditsServiceOptions(catalog_cache_ttl_ms=0))
    assert service._pricing_snapshot("user")[2] == 1
    assert service._pricing_snapshot("user")[2] == 1
    assert store.get_active_catalog.call_count == 1
    store.get_catalog_revision.assert_not_called()

    action = MagicMock(side_effect=[StoreError("stale", details={"sql_state": "PZ003"}), "ok"])
    assert service._with_fresh_quote(action) == "ok"
    assert service._pricing_snapshot("user")[2] == 2
    assert store.get_active_catalog.call_count == 2
    assert store.get_user_plan.call_count == 3


def test_invalidation_refreshes_planless_catalog_even_with_zero_ttl() -> None:
    from bursar.credits.types import CatalogRevision

    store = SimpleNamespace(
        get_user_plan=MagicMock(return_value=SimpleNamespace(plan_id=None, catalog_version=None)),
        get_active_catalog=MagicMock(
            side_effect=[
                CatalogRevision(id="one", version=1, config=CONFIG),
                CatalogRevision(id="two", version=2, config=CONFIG),
            ]
        ),
    )
    service = CreditsService(store=cast(Any, store), options=CreditsServiceOptions(catalog_cache_ttl_ms=0))
    assert service._pricing_snapshot("user")[2] == 1
    service.invalidate_catalog()
    assert service._pricing_snapshot("user")[2] == 2


def test_zero_ttl_concurrent_invalidated_refreshes_coalesce() -> None:
    from bursar.credits.types import CatalogRevision

    entered, release = Event(), Event()

    def fetch() -> CatalogRevision:
        entered.set()
        assert release.wait(5)
        return CatalogRevision(id="one", version=1, config=CONFIG)

    store = SimpleNamespace(get_active_catalog=MagicMock(side_effect=fetch))
    service = CreditsService(
        store=cast(Any, store),
        engine=PricingEngine.from_dict(CONFIG),
        options=CreditsServiceOptions(catalog_cache_ttl_ms=0),
    )
    service.invalidate_catalog()
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(service.refresh_catalog_if_stale)
        assert entered.wait(5)
        second = executor.submit(service.refresh_catalog_if_stale)
        release.set()
        first.result(timeout=5)
        second.result(timeout=5)
    store.get_active_catalog.assert_called_once()


def test_low_balance_uses_actual_crossings_not_cached_user_state() -> None:
    callback = MagicMock()
    service = CreditsService(
        store=cast(Any, SimpleNamespace()),
        options=CreditsServiceOptions(low_balance=LowBalanceConfig(thresholds=[5, 10], on_trigger=callback)),
    )
    service._emit_low_balance("user", Decimal(20), Decimal(4))
    service._emit_low_balance("user", Decimal(4), Decimal(3))
    service._emit_low_balance("user", Decimal(12), Decimal(8))
    assert [call.args[0].data["threshold"] for call in callback.call_args_list] == [Decimal(5), Decimal(10)]


def test_team_and_revocation_crossings_skip_replays() -> None:
    from bursar.credits.types import RevokeCreditsResult, TeamDeductionResult

    callback = MagicMock()
    team = TeamDeductionResult(
        entry_id="entry",
        team_id="team",
        user_id="user",
        amount=Decimal(3),
        team_balance_after=Decimal(4),
        idempotent=False,
    )
    store = SimpleNamespace(
        deduct_team=MagicMock(side_effect=[team, team.model_copy(update={"idempotent": True})]),
        revoke_credits_by_entry_type=MagicMock(
            return_value=RevokeCreditsResult(
                user_id="user", entry_type="grant", revoked=Decimal(3), balance_after=Decimal(4)
            )
        ),
    )
    service = CreditsService(
        store=cast(Any, store),
        options=CreditsServiceOptions(low_balance=LowBalanceConfig(thresholds=[5], on_trigger=callback)),
    )
    service._pricing_snapshot = MagicMock(
        return_value=(  # type: ignore[method-assign]
            SimpleNamespace(rate_card="standard", plan_id=None),
            PricingEngine.from_dict(CONFIG),
            None,
        )
    )
    metrics = UsageMetrics(operation="completion", measures={"tokens": 1})
    service.deduct_team("team", "user", metrics, idempotency_key="team-key")
    service.deduct_team("team", "user", metrics, idempotency_key="team-key")
    service.revoke_credits_by_entry_type("user", "grant")
    assert len(callback.call_args_list) == 2
    assert callback.call_args_list[0].args[0].data["team_id"] == "team"
    assert "team_id" not in callback.call_args_list[1].args[0].data


def test_historical_catalog_cache_is_bounded() -> None:
    from bursar.credits.types import CatalogRevision

    store = SimpleNamespace(
        get_catalog_revision=MagicMock(
            side_effect=lambda version: CatalogRevision(id=str(version), version=version, config=CONFIG)
        )
    )
    service = _service(store)
    for version in range(1, 131):
        service._engine_for_catalog_version(version)
    assert len(service._version_engines) == 128
    assert 1 not in service._version_engines


def test_caller_engine_is_reused_with_custom_store_without_second_plan_read() -> None:
    engine = PricingEngine.from_dict(CONFIG)
    store = SimpleNamespace(
        get_user_plan=MagicMock(return_value=SimpleNamespace(plan_id=None, catalog_version=None)),
        get_active_catalog=MagicMock(side_effect=AssertionError("unexpected catalog lookup")),
    )
    service = CreditsService(
        store=cast(Any, store), engine=engine, options=CreditsServiceOptions(catalog_cache_ttl_ms=0)
    )
    _, actual, version = service._pricing_snapshot("user")
    assert actual is engine
    assert version is None
    store.get_user_plan.assert_called_once_with("user")
    store.get_active_catalog.assert_not_called()


@pytest.mark.parametrize(
    ("code", "exception"),
    [
        ("member_spend_cap_exceeded", CapReachedError),
        ("idempotency_conflict", IdempotencyConflictError),
        ("not_team_member", OperationNotAllowedError),
        ("insufficient_credits", InsufficientCreditsError),
        ("insufficient_headroom", InsufficientCreditsError),
        ("unexpected_failure", StoreError),
    ],
)
def test_team_denials_raise_the_matching_public_error(code: str, exception: type[Exception]) -> None:

    engine = PricingEngine.from_dict(CONFIG)
    store = SimpleNamespace(deduct_team=MagicMock(return_value=SimpleNamespace(error=code)))
    service = _service(store)
    service._maybe_lazy_expire = MagicMock()  # type: ignore[method-assign]
    service._pricing_snapshot = MagicMock(  # type: ignore[method-assign]
        return_value=(SimpleNamespace(plan_id=None, rate_card="standard"), engine, 1)
    )
    with pytest.raises(exception):
        service.deduct_team(
            "team", "user", UsageMetrics(operation="completion", measures={"tokens": 1}), idempotency_key="denied"
        )
    store.deduct_team.assert_called_once()


def test_team_success_without_committed_balance_is_rejected() -> None:

    engine = PricingEngine.from_dict(CONFIG)
    store = SimpleNamespace(deduct_team=MagicMock(return_value=SimpleNamespace(error=None, team_balance_after=None)))
    service = _service(store)
    service._maybe_lazy_expire = MagicMock()  # type: ignore[method-assign]
    service._pricing_snapshot = MagicMock(  # type: ignore[method-assign]
        return_value=(SimpleNamespace(plan_id=None, rate_card="standard"), engine, 1)
    )
    with pytest.raises(StoreError, match="committed balance"):
        service.deduct_team(
            "team", "user", UsageMetrics(operation="completion", measures={"tokens": 1}), idempotency_key="bad"
        )


def test_lease_pricing_uses_admission_revision_and_rate_card() -> None:
    from bursar.credits.types import LeasePricingContext

    pinned = PricingEngine.from_dict(CONFIG)
    store = SimpleNamespace(
        get_lease_pricing_context=MagicMock(
            return_value=LeasePricingContext(
                catalog_version=4,
                plan_id=None,
                plan_key=None,
                rate_card="standard",
                operation="completion",
            )
        )
    )
    service = _service(store)
    service._engine_for_catalog_version = MagicMock(return_value=pinned)  # type: ignore[method-assign]
    amount, _ = service._cost_of(UsageMetrics(operation="completion", measures={"tokens": 1}), "user", lease_id="lease")
    assert amount == Decimal("1.000000")
    service._engine_for_catalog_version.assert_called_once_with(4)


def test_lease_pricing_rejects_missing_and_mismatched_context() -> None:
    from bursar.credits.types import LeasePricingContext

    store = SimpleNamespace(get_lease_pricing_context=MagicMock(return_value=None))
    service = _service(store)
    metrics = UsageMetrics(operation="completion", measures={"tokens": 1})
    with pytest.raises(ValueError, match="user_id"):
        service._cost_of(metrics, lease_id="lease")
    with pytest.raises(LeaseNotFoundError):
        service._cost_of(metrics, "user", lease_id="lease")
    store.get_lease_pricing_context.return_value = LeasePricingContext(
        catalog_version=4,
        plan_id=None,
        plan_key=None,
        rate_card="standard",
        operation="other",
    )
    with pytest.raises(ValueError, match="reserved operation"):
        service._cost_of(metrics, "user", lease_id="lease")


def test_metadata_aliases_coalesce_and_reject_conflicts() -> None:
    from bursar.credits.types import CreditMetadata

    metadata = CreditMetadata(reference_id="42", referenceId="42", trace_id="0123456789abcdef0123456789abcdef")
    assert metadata.reference_id == "42"
    assert metadata.model_dump(by_alias=True, exclude_none=True)["referenceId"] == "42"
    with pytest.raises(ValueError, match="conflicting metadata fields"):
        CreditMetadata(reference_id="first", referenceId="second")


def test_failed_quota_poll_does_not_fail_committed_operation() -> None:
    store = SimpleNamespace(list_quota_events=MagicMock(side_effect=RuntimeError("quota service unavailable")))
    service = _service(store)
    service._emit_quota_events("user", "receipt")
    store.list_quota_events.assert_not_called()
    service._emitter = MagicMock()
    service._emit_quota_events("user", "receipt")
    store.list_quota_events.assert_called_once()


@pytest.mark.parametrize(
    "fields", [{"trace_id": "bad"}, {"span_id": "bad"}, {"provider_request_id": "x" * 513}, {"reference_id": 3}]
)
def test_metadata_rejects_invalid_known_fields(fields: dict[str, object]) -> None:
    from pydantic import ValidationError

    from bursar.credits.types import CreditMetadata

    with pytest.raises(ValidationError):
        CreditMetadata(**fields)


def test_canonical_decimal_supports_large_coefficients_with_pure_python_decimal() -> None:
    import _pydecimal
    import sys

    from bursar.credits.service import _canonical_decimal

    limit = sys.get_int_max_str_digits()
    long_fraction = _pydecimal.Decimal((0, (1,) * 5000, -4999))
    long_integer = _pydecimal.Decimal((1, (1,), 10000))
    assert _canonical_decimal(long_fraction) == "1." + "1" * 4999
    assert _canonical_decimal(long_integer) == "-1" + "0" * 10000
    assert _canonical_decimal(_pydecimal.Decimal((0, (1,) + (0,) * 17000, -17000))) == "1"
    with pytest.raises(ValueError, match="maximum encoded size"):
        _canonical_decimal(_pydecimal.Decimal((0, (1,), 16384)))
    assert sys.get_int_max_str_digits() == limit

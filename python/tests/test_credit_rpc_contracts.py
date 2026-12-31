from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from unittest.mock import Mock

import pytest

from bursar import (
    ConcurrencyLimitError,
    ConfigError,
    FeatureNotEntitledError,
    IdempotencyConflictError,
    InsufficientCreditsError,
    LeaseExpiredError,
    LeaseNotFoundError,
    OperationNotAllowedError,
    QuotaExceededError,
    StoreError,
)
from bursar.credits.postgres.repositories.analytics import AnalyticsRepository
from bursar.credits.postgres.repositories.balance import BalanceRepository
from bursar.credits.postgres.repositories.catalog import CatalogRepository
from bursar.credits.postgres.repositories.deduction import DeductionRepository
from bursar.credits.postgres.repositories.lease import LeaseRepository
from bursar.credits.postgres.repositories.plan import PlanRepository
from bursar.credits.postgres.repositories.schemas import (
    CreateLeaseParams,
    DeductParams,
    SettleLeaseParams,
)
from bursar.credits.postgres.repositories.team import TeamRepository
from bursar.credits.postgres.store import PostgresStore
from bursar.credits.service import CreditsService
from bursar.metrics import UsageMetrics

USER_ID = "00000000-0000-0000-0000-000000000901"
LEASE_ID = "00000000-0000-0000-0000-000000000902"
ENTRY_ID = "00000000-0000-0000-0000-000000000903"
USAGE_ID = "00000000-0000-0000-0000-000000000904"
TEAM_ID = "00000000-0000-0000-0000-000000000905"


def test_operation_receipt_maps_durable_row_and_missing_result(monkeypatch: pytest.MonkeyPatch) -> None:
    store = object.__new__(PostgresStore)
    row = {
        "kind": "lease",
        "receipt_id": LEASE_ID,
        "operation": "completion",
        "requested": Decimal("2.5"),
        "charged": None,
        "allowance_amount": Decimal("1"),
        "status": "active",
        "expires_at": datetime(2026, 1, 1, tzinfo=UTC),
        "ledger_entry_id": None,
        "usage_charge_id": None,
    }
    monkeypatch.setattr(store, "_callproc", lambda name, params: [row])
    result = store.get_operation_receipt(USER_ID, "request-1", "lease")
    assert result is not None and result.receipt_id == LEASE_ID
    assert result.requested == Decimal("2.5") and result.status == "active"
    monkeypatch.setattr(store, "_callproc", lambda name, params: [])
    assert store.get_operation_receipt(USER_ID, "missing", "lease") is None


def test_usage_metadata_preserves_typed_dimensions() -> None:
    service = object.__new__(CreditsService)
    metadata = service._build_tx_metadata(
        UsageMetrics(
            operation="search",
            measures={"queries": 1},
            dimensions={"provider": "linkup", "max_results": 12, "cached": False},
        ),
        Decimal("0"),
        "search-1",
        None,
    )

    assert metadata.dimensions == {
        "provider": "linkup",
        "max_results": "12",
        "cached": False,
    }
    assert metadata.model_dump(mode="json")["dimensions"] == {
        "provider": "linkup",
        "max_results": "12",
        "cached": False,
    }


def test_top_users_rejects_unbounded_limits_before_querying() -> None:
    store = object.__new__(PostgresStore)
    now = datetime.now(UTC)
    assert store.top_users(0, now, now) == []
    for invalid in (-1, True, None):
        with pytest.raises(ValueError, match="limit"):
            store.top_users(cast(Any, invalid), now, now)


def test_analytics_repository_mirrors_canonical_rpc_shapes() -> None:
    calls: list[tuple[str, list[object]]] = []

    def callproc(name: str, params: list[object]) -> list[object]:
        calls.append((name, params))
        if name == "aggregate_usage_stats":
            return [
                {
                    "total_credits_consumed": "12.5",
                    "active_users": 3,
                    "avg_daily_spend": "4.1",
                    "top_model": "gpt-5",
                    "top_user": USER_ID,
                }
            ]
        if name == "spend_by_user":
            return [{"subject_id": USER_ID, "total_spend": "8.5", "charge_count": 2}]
        if name == "list_ledger":
            return [
                {
                    "entry_id": ENTRY_ID,
                    "account_id": USER_ID,
                    "actor_user_id": None,
                    "amount": "-8.5",
                    "entry_type": "usage",
                    "operation": "completion",
                    "reference_entry_id": None,
                    "idempotency_key": "usage-1",
                    "metadata": {"operation": "completion"},
                    "created_at": "2030-01-01T00:00:00+00:00",
                }
            ]
        if name == "list_usage_charges":
            return [
                {
                    "usage_id": USAGE_ID,
                    "account_id": USER_ID,
                    "operation": "completion",
                    "requested": "10",
                    "charged": "8.5",
                    "allowance_requested": "10",
                    "allowance_covered": "1.5",
                    "billing_disposition": "billable",
                    "feature": "chat",
                    "model": "gpt-5",
                    "region": "in-west",
                    "event_at": "2030-01-01T00:00:00+00:00",
                    "idempotency_key": "usage-1",
                    "metadata": {"request": "one"},
                    "created_at": "2030-01-01T00:00:00+00:00",
                }
            ]
        raise AssertionError(f"unexpected RPC: {name}")

    repository = AnalyticsRepository(callproc)
    aggregate = repository.aggregate_stats("2029-01-01", "2030-01-01")
    top = repository.spend_by_user("2029-01-01", "2030-01-01", 1)
    ledger = repository.list_ledger_entries(
        USER_ID,
        ["usage"],
        "2029-01-01",
        "2030-01-01",
        25,
        "2030-01-01T00:00:00+00:00",
        ENTRY_ID,
        usage_only=True,
    )
    usage = repository.list_usage_charges(
        USER_ID,
        "2029-01-01",
        "2030-01-01",
        201,
        "2030-01-01T00:00:00+00:00",
        USAGE_ID,
        False,
    )

    assert aggregate.active_users == 3
    assert calls[1] == ("spend_by_user", ["2029-01-01", "2030-01-01", 1])
    assert top[0].subject_id == USER_ID
    assert top[0].charge_count == 2
    assert top[0].total_spend == "8.5"
    assert ledger[0].entry_id == ENTRY_ID
    assert ledger[0].operation == "completion"
    assert calls[-2][0] == "list_ledger"
    ledger_params = calls[-2][1]
    assert ledger_params[:4] == [
        USER_ID,
        "2030-01-01T00:00:00+00:00",
        ENTRY_ID,
        25,
    ]
    assert cast(Any, ledger_params[4]).getquoted() == b"ARRAY['usage']"
    assert ledger_params[5:] == ["2029-01-01", "2030-01-01", True]
    assert usage[0].usage_id == USAGE_ID
    assert usage[0].allowance_covered == "1.5"
    assert usage[0].billing_disposition == "billable"
    assert calls[-1] == (
        "list_usage_charges",
        [
            USER_ID,
            "2030-01-01T00:00:00+00:00",
            USAGE_ID,
            201,
            "2029-01-01",
            "2030-01-01",
            False,
        ],
    )


def test_lease_repository_reads_create_and_settle_results_from_the_mutations() -> None:
    calls: list[tuple[str, list[object]]] = []
    expires_at = datetime(2030, 1, 1, tzinfo=UTC)

    def callproc(name: str, params: list[object]) -> list[object]:
        calls.append((name, params))
        if name == "create_lease_for_operation":
            return [
                {
                    "lease_id": LEASE_ID,
                    "status": "active",
                    "reserved_amount": "12",
                    "expires_at": expires_at,
                    "minimum_balance": "0",
                    "available": "88",
                    "reserved_total": "12",
                    "error_code": None,
                }
            ]
        if name == "settle_lease":
            return [
                {
                    "charge_id": USAGE_ID,
                    "ledger_entry_id": ENTRY_ID,
                    "settled_amount": "8",
                    "allowance_covered": "2",
                    "balance_after": "92",
                    "bucket_breakdown": {"purchased": "6"},
                    "replayed": False,
                    "error_code": None,
                }
            ]
        raise AssertionError(f"unexpected RPC: {name}")

    repository = LeaseRepository(callproc)
    created = repository.create_lease(
        CreateLeaseParams(
            user_id=USER_ID,
            amount="12",
            operation_type="completion",
            idempotency_key="chat:reserve",
            ttl_seconds=600,
            metadata='{"reference_type":"chat"}',
            feature="tutor_chat",
            measures='{"input_tokens":"10"}',
            dimensions='{"model":"test-model"}',
            minimum_balance="0",
            max_concurrent=1,
        )
    )
    settled = repository.settle_lease(
        SettleLeaseParams(
            user_id=USER_ID,
            lease_id=LEASE_ID,
            amount="8",
            idempotency_key="chat:settle",
            feature="tutor_chat",
            model="test-model",
            measures='{"input_tokens":"6"}',
            dimensions='{"model":"test-model"}',
            metadata='{"reference_type":"chat"}',
        )
    )

    assert calls[0] == (
        "create_lease_for_operation",
        [
            USER_ID,
            "completion",
            "12",
            "chat:reserve",
            "600 seconds",
            '{"reference_type":"chat"}',
            "tutor_chat",
            '{"input_tokens":"10"}',
            '{"model":"test-model"}',
            "0",
            1,
        ],
    )
    assert len(calls) == 2
    assert calls[1] == (
        "settle_lease",
        [
            USER_ID,
            LEASE_ID,
            "8",
            "chat:settle",
            "tutor_chat",
            "test-model",
            None,
            '{"input_tokens":"6"}',
            '{"model":"test-model"}',
            '{"reference_type":"chat"}',
        ],
    )
    assert created is not None
    assert created.expires_at == expires_at
    assert created.minimum_balance == "0"
    assert created.available == "88"
    assert created.reserved_total == "12"
    assert settled is not None
    assert str(settled.charge_id) == USAGE_ID
    assert settled.amount == "6"
    assert settled.balance_after == "92"
    assert settled.allowance_consumed == "2"
    assert settled.bucket_breakdown == {"purchased": "6"}


def test_credit_repository_postconditions_use_canonical_six_place_amounts() -> None:
    def lease_callproc(name: str, _params: list[object]) -> list[object]:
        if name == "settle_lease":
            return [
                {
                    "charge_id": USAGE_ID,
                    "ledger_entry_id": ENTRY_ID,
                    "settled_amount": "8.123457",
                    "allowance_covered": "0",
                    "balance_after": "91.876543",
                    "bucket_breakdown": {},
                    "replayed": False,
                    "error_code": None,
                }
            ]
        raise AssertionError(f"unexpected RPC: {name}")

    settled = LeaseRepository(lease_callproc).settle_lease(
        SettleLeaseParams(
            user_id=USER_ID,
            lease_id=LEASE_ID,
            amount="8.1234565",
            idempotency_key="chat:canonical-settle",
            feature=None,
            model=None,
            measures="{}",
            dimensions="{}",
            metadata="{}",
        )
    )

    def team_callproc(name: str, _params: list[object]) -> list[object]:
        assert name == "deduct_team"
        return [
            {
                "entry_id": ENTRY_ID,
                "team_id": TEAM_ID,
                "subject_id": USER_ID,
                "amount": "1.000001",
                "balance_after": "98.999999",
                "replayed": False,
                "error_code": None,
            }
        ]

    team_charge = TeamRepository(team_callproc).deduct_team(
        TEAM_ID,
        USER_ID,
        "1.0000005",
        "team:canonical-charge",
        "team_usage",
        "{}",
    )

    assert Decimal(str(settled.amount)) == Decimal("8.123457")
    assert Decimal(str(team_charge.amount)) == Decimal("1.000001")


def test_balance_repository_reads_committed_snapshot_in_one_call() -> None:
    calls: list[str] = []

    def callproc(name: str, _params: list[object]) -> list[object]:
        calls.append(name)
        return [
            {
                "entry_id": ENTRY_ID,
                "balance_after": "10",
                "lifetime_purchased": "10",
                "resolved_bucket_key": "default",
                "replayed": False,
                "error_code": None,
            }
        ]

    result = BalanceRepository(callproc).add_credits(USER_ID, "10", "purchase", "{}", None, None, "purchase-1")
    assert result.bucket == "default"
    assert Decimal(str(result.lifetime_purchased)) == Decimal(10)
    assert calls == ["post_credit"]


@pytest.mark.parametrize(("amount", "expected"), [("0.0000005", "0.000001"), ("-0.0000005", "-0.000001")])
def test_balance_repository_returns_rounded_committed_amount(amount: str, expected: str) -> None:
    def callproc(_name: str, _params: list[object]) -> list[object]:
        return [
            {
                "entry_id": ENTRY_ID,
                "balance_after": "1",
                "lifetime_purchased": "1",
                "resolved_bucket_key": "default" if Decimal(amount) > 0 else None,
                "replayed": True,
                "error_code": None,
            }
        ]

    result = BalanceRepository(callproc).add_credits(USER_ID, amount, "purchase", "{}", None, None, "key")
    assert Decimal(str(result.amount)) == Decimal(expected)
    assert result.idempotent is True


def test_balance_repository_executes_every_grant_program_award() -> None:
    calls: list[tuple[str, list[object]]] = []

    def callproc(name: str, params: list[object]) -> list[object]:
        calls.append((name, params))
        return [
            {
                "grant_event_id": "00000000-0000-0000-0000-000000000910",
                "grant_award_id": "00000000-0000-0000-0000-000000000911",
                "recipient_subject_id": USER_ID,
                "ledger_entry_id": ENTRY_ID,
                "amount": "12.5",
                "replayed": False,
                "error_code": None,
            }
        ]

    awards = BalanceRepository(callproc).execute_grant_program(
        "manual",
        "welcome_bonus",
        USER_ID,
        "event-42",
        None,
        "US",
        '{"campaign":"summer"}',
    )

    assert calls == [
        (
            "execute_grant_program",
            ["manual", "welcome_bonus", USER_ID, "event-42", None, "US", '{"campaign":"summer"}'],
        )
    ]
    assert len(awards) == 1
    assert awards[0].amount == "12.5"
    assert str(awards[0].recipient_subject_id) == USER_ID


def test_account_provisioning_maps_awards_and_catalog_errors() -> None:
    from bursar.errors import CatalogNotLoadedError, ConfigError

    response = {
        "plan_key": "starter",
        "plan_assigned": True,
        "error_code": None,
        "grants": [
            {
                "grant_event_id": USER_ID,
                "grant_award_id": ENTRY_ID,
                "recipient_subject_id": USER_ID,
                "ledger_entry_id": ENTRY_ID,
                "amount": "12.5",
                "replayed": False,
                "error_code": None,
            }
        ],
    }
    calls = []

    def callproc(name, params):
        calls.append((name, params))
        return [response]

    repository = BalanceRepository(callproc)
    plan, assigned, grants = repository.provision_subject_account(USER_ID, "signup", "US", "{}")
    assert (plan, assigned, grants[0].amount) == ("starter", True, "12.5")
    assert calls == [("provision_subject_account", [USER_ID, "signup", "US", "{}"])]
    for code, error_type in [("missing_active_catalog", CatalogNotLoadedError), ("missing_default_plan", ConfigError)]:
        response["error_code"] = code
        with pytest.raises(error_type):
            repository.provision_subject_account(USER_ID, "signup", None, "{}")


def test_catalog_history_fetches_documents_only_for_the_selected_revision() -> None:
    summary = {
        "id": "00000000-0000-0000-0000-000000000905",
        "revision_no": 2,
        "status": "retired",
        "label": None,
        "created_at": "2030-01-01T00:00:00Z",
    }
    query = Mock(side_effect=[[summary], [{**summary, "source_document": {"version": 1}}], []])
    repository = CatalogRepository(Mock(), query)

    assert [row.version for row in repository.get_catalog_history()] == [2]
    history_sql = query.call_args.args[0]
    assert "FROM bursar.catalog_history ORDER BY revision_no DESC LIMIT 500" in history_sql
    assert "source_document" not in history_sql and "*" not in history_sql

    revision = repository.get_catalog_revision(2)
    sql, params = query.call_args.args
    assert "FROM bursar.catalog_history WHERE revision_no = %s::bigint" in sql
    assert "source_document" in sql and params == [2]
    assert revision is not None
    assert revision.version == 2
    assert revision.active is False
    assert revision.config == {"version": 1}
    assert repository.get_catalog_revision(3) is None


def test_plan_repository_uses_public_subject_plan_projection() -> None:
    calls: list[tuple[str, list[object]]] = []

    def callproc(name: str, params: list[object]) -> list[object]:
        calls.append((name, params))
        return [
            {
                "user_id": USER_ID,
                "plan_id": "00000000-0000-0000-0000-000000000906",
                "plan_key": "pro",
                "plan_label": "Pro",
                "plan_assigned_at": datetime(2026, 1, 1, tzinfo=UTC),
                "plan_assignment_ends_at": None,
                "assignment_source_type": "manual",
                "assignment_source_id": None,
                "catalog_revision_pinned": False,
                "rate_card": "standard",
                "allowed_operations": ["completion"],
                "operation_access": "listed",
                "credit_allowance_amount": "100",
                "credit_allowance_priority": 15,
                "credit_allowance_reset_unit": "month",
                "credit_allowance_reset_count": 1,
                "credit_allowance_reset_anchor": "calendar",
                "credit_allowance_reset_timezone": "UTC",
                "credit_policy_type": "credit_line",
                "credit_limit": "20",
                "admission_max_in_flight": 3,
                "operation_admission": {"completion": {"max_in_flight": 1}},
                "deferred_settlement": {"completion": "assist"},
                "catalog_revision_no": 4,
                "entitlements": {"tutor_chat": {"value": True}},
            }
        ]

    repository = PlanRepository(callproc, lambda _query, _params: [])
    plan = repository.get_user_plan(USER_ID)

    assert calls == [("get_subject_plan", [USER_ID])]
    assert plan is not None
    assert plan.plan_key == "pro"
    assert plan.operation_access == "listed"
    assert plan.catalog_revision_no == 4
    assert plan.credit_policy_type == "credit_line"
    assert plan.credit_limit == "20"
    assert plan.operation_admission["completion"].max_in_flight == 1

    store = object.__new__(PostgresStore)
    vars(store)["_plan_repo"] = repository
    public_plan = store.get_user_plan(USER_ID)

    assert public_plan.catalog_version == 4
    assert public_plan.operation_access == "listed"
    assert public_plan.allowance is not None
    assert public_plan.allowance.priority == 15
    assert public_plan.credit_policy is not None
    assert public_plan.credit_policy.type == "credit_line"
    assert public_plan.credit_policy.credit_limit == Decimal("20")
    assert public_plan.admission is not None
    assert public_plan.admission.operations["completion"].max_in_flight == 1


def test_refund_repository_uses_entry_scoped_idempotent_rpc() -> None:
    calls: list[tuple[str, list[object]]] = []

    def callproc(name: str, params: list[object]) -> list[object]:
        calls.append((name, params))
        return [
            {
                "entry_id": ENTRY_ID,
                "subject_id": USER_ID,
                "amount": "8",
                "balance_after": "100",
                "replayed": False,
                "error_code": None,
            }
        ]

    result = DeductionRepository(callproc).refund_credits(
        ENTRY_ID,
        None,
        "curriculum:job-1:refund",
        "curriculum_pipeline_failed",
        '{"job_id":"job-1"}',
    )

    assert calls == [
        (
            "refund_credit_by_entry",
            [
                ENTRY_ID,
                None,
                "curriculum:job-1:refund",
                "curriculum_pipeline_failed",
                '{"job_id":"job-1"}',
            ],
        )
    ]
    assert result is not None
    assert str(result.user_id) == USER_ID
    assert result.amount == "8"


def test_deduction_repository_preserves_operation_usage_dimensions() -> None:
    calls: list[tuple[str, list[object]]] = []

    def callproc(name: str, params: list[object]) -> list[object]:
        calls.append((name, params))
        if name == "post_usage":
            return [
                {
                    "charge_id": USAGE_ID,
                    "ledger_entry_id": ENTRY_ID,
                    "requested": "10",
                    "charged": "8",
                    "allowance_covered": "2",
                    "replayed": False,
                    "error_code": None,
                    "balance_after": "90",
                    "bucket_breakdown": {"purchased": "8"},
                }
            ]
        raise AssertionError(f"unexpected RPC: {name}")

    result = DeductionRepository(callproc).deduct_with_allowance(
        DeductParams(
            user_id=USER_ID,
            operation="completion",
            amount="10",
            idempotency_key="usage-1",
            feature="chat",
            model="gpt-5",
            region="in-west",
            measures='{"tokens":100}',
            dimensions='{"model":"gpt-5","region":"in-west"}',
            metadata='{"request":"one"}',
        )
    )

    assert len(calls) == 1
    assert calls[0] == (
        "post_usage",
        [
            USER_ID,
            "completion",
            "10",
            "usage-1",
            "billable",
            "chat",
            "gpt-5",
            "in-west",
            '{"request":"one"}',
            '{"tokens":100}',
            '{"model":"gpt-5","region":"in-west"}',
            None,
            None,
        ],
    )
    assert result is not None
    assert str(result.user_id) == USER_ID
    assert result.balance_after == "90"
    assert result.bucket_breakdown == {"purchased": "8"}


@pytest.mark.parametrize("debit", [{"charged": "1"}, {"allowance_covered": "1"}, {"ledger_entry_id": ENTRY_ID}])
def test_record_only_usage_rejects_a_debit(debit: dict[str, str]) -> None:
    row = {
        "charge_id": USAGE_ID,
        "requested": "1",
        "ledger_entry_id": None,
        "charged": "0",
        "allowance_covered": "0",
        "balance_after": None,
        "bucket_breakdown": None,
        "replayed": False,
        "error_code": None,
        **debit,
    }
    params = DeductParams(
        user_id=USER_ID,
        operation="completion",
        amount="1",
        idempotency_key="record-only",
        feature=None,
        model=None,
        region=None,
        metadata="{}",
        measures="{}",
        dimensions="{}",
    )
    with pytest.raises(StoreError, match="row validation failed"):
        DeductionRepository(Mock(return_value=[row])).record_usage(params)


def test_deduction_repository_records_child_usage_without_a_ledger_debit() -> None:
    calls: list[tuple[str, list[object]]] = []

    def callproc(name: str, params: list[object]) -> list[object]:
        calls.append((name, params))
        assert name == "post_usage"
        return [
            {
                "charge_id": USAGE_ID,
                "requested": "12",
                "ledger_entry_id": None,
                "balance_after": None,
                "bucket_breakdown": None,
                "charged": "0",
                "allowance_covered": "0",
                "replayed": False,
                "error_code": None,
            }
        ]

    result = DeductionRepository(callproc).record_usage(
        DeductParams(
            user_id=USER_ID,
            operation="roadmap_gen",
            amount="12",
            idempotency_key="roadmap-1:usage:outline",
            feature=None,
            model=None,
            region=None,
            metadata='{"usage_kind":"job_event"}',
            measures='{"jobs":0}',
            dimensions='{"model":"linkup"}',
        )
    )

    assert result is not None
    assert str(result.charge_id) == USAGE_ID
    assert result.requested == "12"
    assert calls[0] == (
        "post_usage",
        [
            USER_ID,
            "roadmap_gen",
            "12",
            "roadmap-1:usage:outline",
            "record_only",
            None,
            None,
            None,
            '{"usage_kind":"job_event"}',
            '{"jobs":0}',
            '{"model":"linkup"}',
            None,
            None,
        ],
    )


@pytest.mark.parametrize(
    ("error", "exception"),
    [
        ("max_concurrent_reached", ConcurrencyLimitError),
        ("quota_exceeded", QuotaExceededError),
        ("feature_not_entitled", FeatureNotEntitledError),
        ("operation_not_allowed", OperationNotAllowedError),
        ("insufficient_headroom", InsufficientCreditsError),
        ("expired_lease", LeaseExpiredError),
        ("missing_lease", LeaseNotFoundError),
        ("released_lease", LeaseNotFoundError),
    ],
)
def test_revamped_lease_error_codes_map_to_public_domain_errors(
    error: str,
    exception: type[Exception],
) -> None:
    service = object.__new__(CreditsService)

    with pytest.raises(exception):
        service._raise_lease_error(error, USER_ID, Decimal("1"))


@pytest.mark.parametrize(
    ("error", "exception"),
    [
        ("feature_not_entitled", FeatureNotEntitledError),
        ("operation_not_allowed", OperationNotAllowedError),
        ("missing_quota_measure", ConfigError),
        ("insufficient_headroom", InsufficientCreditsError),
        ("idempotency_conflict", IdempotencyConflictError),
    ],
)
def test_deduction_error_codes_map_to_public_domain_errors(
    error: str,
    exception: type[Exception],
) -> None:
    service = object.__new__(CreditsService)
    service._emitter = None
    metrics = UsageMetrics(operation="completion", measures={}, dimensions={})

    with pytest.raises(exception):
        service._raise_deduct_error(error, USER_ID, Decimal("1"), metrics)


def test_terminal_lease_replay_cannot_authorize_work() -> None:
    from bursar.credits.postgres.repositories.schemas import CreateLeaseParams

    def callproc(name: str, params: list[object]) -> list[object]:
        assert name == "create_lease_for_operation"
        assert params[-2:] == [USER_ID, 42]
        return [
            {
                "lease_id": LEASE_ID,
                "status": "settled",
                "reserved_amount": "1",
                "minimum_balance": "0",
                "available": "9",
                "reserved_total": "0",
                "expires_at": datetime(2030, 1, 1, tzinfo=UTC),
                "error_code": None,
            }
        ]

    result = LeaseRepository(callproc).create_lease(
        CreateLeaseParams(
            user_id=USER_ID,
            operation_type="completion",
            amount="1",
            idempotency_key="key",
            metadata="{}",
            measures="{}",
            dimensions="{}",
            expected_plan_id=USER_ID,
            expected_revision_no=42,
        )
    )
    assert result.lease_id is None
    assert result.error == "settled_lease"


def test_lease_renewal_returns_expiry_and_floor_without_another_read() -> None:
    expires_at = datetime(2030, 1, 1, tzinfo=UTC)

    def callproc(name: str, params: list[object]) -> list[object]:
        assert name == "change_lease"
        assert params == [USER_ID, LEASE_ID, "renew", "60 seconds"]
        return [
            {
                "lease_id": LEASE_ID,
                "status": "active",
                "reserved_amount": "1",
                "minimum_balance": "-0.000001",
                "available": "8.000001",
                "reserved_total": "3",
                "expires_at": expires_at,
                "error_code": None,
            }
        ]

    store = object.__new__(PostgresStore)
    client = Mock()
    client.run_in_transaction.side_effect = lambda callback: callback()
    client.callproc.side_effect = callproc
    store._client = client
    result = store.renew_lease(USER_ID, LEASE_ID, 60)
    client.callproc.assert_called_once()
    assert result.expires_at == expires_at.isoformat()
    assert result.minimum_balance == Decimal("-0.000001")
    assert result.billing_mode == "overdraft"
    assert result.available == Decimal("8.000001")
    assert result.reserved_total == Decimal("3")


@pytest.mark.parametrize("breakdown", [None, {"purchased": 1.1}])
def test_incomplete_or_lossy_charge_receipts_are_rejected_before_commit(breakdown: object) -> None:
    def callproc(name: str, params: list[object]) -> list[object]:
        assert name == "post_usage"
        return [
            {
                "charge_id": USAGE_ID,
                "ledger_entry_id": ENTRY_ID,
                "requested": "1",
                "charged": "1",
                "allowance_covered": "0",
                "balance_after": "9",
                "bucket_breakdown": breakdown,
                "replayed": False,
                "error_code": None,
            }
        ]

    with pytest.raises(StoreError) as caught:
        DeductionRepository(callproc).deduct_with_allowance(
            DeductParams(
                user_id=USER_ID,
                operation="completion",
                amount="1",
                idempotency_key="key",
                feature=None,
                model=None,
                region=None,
                metadata="{}",
                measures="{}",
                dimensions="{}",
            )
        )
    assert not caught.value.indeterminate


def test_decimal_adapter_rejects_lossy_float_before_pydantic_coercion() -> None:
    from bursar.credits.postgres.repositories._utils import validate_row
    from bursar.credits.postgres.repositories.schemas import BalanceRow
    from bursar.credits.postgres.store import _dec, _dec_map

    with pytest.raises(StoreError):
        _dec(9007199254740992.0)
    with pytest.raises(StoreError):
        _dec_map({"purchased": 1.1})
    with pytest.raises(StoreError):
        validate_row(BalanceRow, {"user_id": "user", "balance": 1.1, "lifetime_purchased": "0"}, "balance")
    assert _dec_map({"purchased": Decimal("9007199254740993.123456")}) == {
        "purchased": Decimal("9007199254740993.123456")
    }


def test_incomplete_lease_receipt_is_rejected_before_commit() -> None:
    def callproc(name: str, params: list[object]) -> list[object]:
        assert name == "create_lease_for_operation"
        return [{"lease_id": LEASE_ID, "status": "active", "reserved_amount": "1", "error_code": None}]

    with pytest.raises(StoreError) as caught:
        LeaseRepository(callproc).create_lease(
            CreateLeaseParams(
                user_id=USER_ID,
                operation_type="completion",
                amount="1",
                idempotency_key="key",
                metadata="{}",
                measures="{}",
                dimensions="{}",
            )
        )
    assert not caught.value.indeterminate


def test_team_repository_rejects_mismatched_committed_amount() -> None:
    def callproc(name: str, params: list[object]) -> list[object]:
        return [
            {
                "entry_id": ENTRY_ID,
                "team_id": TEAM_ID,
                "subject_id": USER_ID,
                "amount": "2",
                "balance_after": "8",
                "replayed": False,
                "error_code": None,
            }
        ]

    with pytest.raises(StoreError) as caught:
        TeamRepository(callproc).deduct_team(TEAM_ID, USER_ID, "1", "key", "completion", "{}")
    assert caught.value.indeterminate


def test_settlement_rejects_mismatched_amount_before_commit() -> None:
    def callproc(name: str, params: list[object]) -> list[object]:
        return [
            {
                "charge_id": USAGE_ID,
                "ledger_entry_id": ENTRY_ID,
                "settled_amount": "2",
                "balance_after": "8",
                "allowance_covered": "0",
                "bucket_breakdown": {"purchased": "2"},
                "replayed": False,
                "error_code": None,
            }
        ]

    with pytest.raises(StoreError) as caught:
        LeaseRepository(callproc).settle_lease(
            SettleLeaseParams(
                user_id=USER_ID,
                lease_id=LEASE_ID,
                amount="1",
                idempotency_key="key",
                metadata="{}",
                measures="{}",
                dimensions="{}",
            )
        )
    assert not caught.value.indeterminate


def test_malformed_team_success_is_indeterminate() -> None:
    def callproc(name: str, params: list[object]) -> list[object]:
        return [
            {
                "entry_id": ENTRY_ID,
                "team_id": TEAM_ID,
                "subject_id": USER_ID,
                "amount": "1",
                "balance_after": None,
                "replayed": False,
                "error_code": None,
            }
        ]

    with pytest.raises(StoreError) as caught:
        TeamRepository(callproc).deduct_team(TEAM_ID, USER_ID, "1", "key", "completion", "{}")
    assert caught.value.indeterminate


@pytest.mark.parametrize("covered", [None, "NaN", "1.000001", "-0.000001", 0.1])
def test_invalid_settlement_allowance_is_rejected_before_commit(covered: object) -> None:
    def callproc(name: str, params: list[object]) -> list[object]:
        assert name == "settle_lease"
        return [
            {
                "charge_id": USAGE_ID,
                "ledger_entry_id": ENTRY_ID,
                "settled_amount": "1",
                "balance_after": "9",
                "allowance_covered": covered,
                "bucket_breakdown": {"purchased": "1"},
                "replayed": False,
                "error_code": None,
            }
        ]

    with pytest.raises(StoreError) as caught:
        LeaseRepository(callproc).settle_lease(
            SettleLeaseParams(
                user_id=USER_ID,
                lease_id=LEASE_ID,
                amount="1",
                idempotency_key="key",
                metadata="{}",
                measures="{}",
                dimensions="{}",
            )
        )
    assert not caught.value.indeterminate


@pytest.mark.parametrize(
    ("status", "error", "reason"),
    [("released", None, None), ("settled", None, "settled"), ("active", "missing_lease", "missing_lease")],
)
def test_lease_release_preserves_terminal_result(status: str, error: str | None, reason: str | None) -> None:
    callproc = Mock(return_value=[{"status": status, "error_code": error}])
    result = LeaseRepository(callproc).release_lease(USER_ID, LEASE_ID)
    callproc.assert_called_once_with("change_lease", [USER_ID, LEASE_ID, "release"])
    assert result.released == (reason is None)
    assert result.reason == reason


def test_lease_repository_rejects_invalid_control_results() -> None:
    repository = LeaseRepository(lambda name, params: [{"status": "released", "error_code": "invalid_request"}])
    with pytest.raises(StoreError, match="invalid lease status"):
        repository.release_lease(USER_ID, LEASE_ID)
    with pytest.raises(StoreError, match="non-negative integer"):
        repository.expire_leases(1)
    with pytest.raises(ValueError, match="positive integer"):
        repository.renew_lease(USER_ID, LEASE_ID, 0)
    assert LeaseRepository(lambda name, params: []).get_pricing_context(USER_ID, LEASE_ID) is None


def test_lease_renewal_propagates_database_denial() -> None:
    repository = LeaseRepository(
        lambda name, params: [
            {
                "lease_id": None,
                "status": "expired",
                "reserved_amount": "0",
                "expires_at": None,
                "minimum_balance": None,
                "available": None,
                "reserved_total": None,
                "error_code": "lease_expired",
            }
        ]
    )
    result = repository.renew_lease(USER_ID, LEASE_ID, 60)
    assert result.lease_id is None
    assert result.error == "lease_expired"


def test_team_removal_rejects_non_boolean_database_result() -> None:
    with pytest.raises(StoreError, match="boolean"):
        TeamRepository(lambda name, params: ["false"]).remove_team_member(TEAM_ID, USER_ID)


@pytest.mark.parametrize("response", [False, "true"])
def test_team_member_addition_rejects_unsuccessful_database_response(response: object) -> None:
    with pytest.raises(StoreError) as caught:
        TeamRepository(lambda name, params: [response]).add_team_member(TEAM_ID, USER_ID, "member", None)
    assert caught.value.indeterminate is (response == "true")


def test_missing_team_balance_returns_none() -> None:
    assert TeamRepository(lambda name, params: []).get_team_balance(TEAM_ID) is None

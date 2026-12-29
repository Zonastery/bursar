"""Parity tests for JavaScript ``tests/storage.test.ts``."""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import ModuleType
from typing import Any, cast
from unittest.mock import Mock
from uuid import UUID

import pytest

from bursar import CatalogNotLoadedError
from bursar.errors import ConfigError
from bursar.storage import (
    BillingEventPayloadExport,
    BursarRuntimeOptions,
    BursarRuntimeStartOptions,
    ClickHouseUsageStore,
    ClickHouseUsageStoreOptions,
    OutboxEvent,
    OutboxRunResult,
    OutboxWorker,
    OutboxWorkerOptions,
    S3BillingArchive,
    S3BillingArchiveOptions,
    S3Credentials,
    UsageChargeExport,
    create_bursar_runtime,
)

TENANT_ID = "00000000-0000-0000-0000-000000000001"

OUTBOX_EVENT = OutboxEvent(
    event_id="42",
    tenant_id=TENANT_ID,
    topic="usage.charge_recorded",
    aggregate_type="credit_usage_charge",
    aggregate_id="00000000-0000-0000-0000-000000000042",
    payload_version=1,
    payload={},
    claim_token="00000000-0000-0000-0000-000000000099",
    attempt_count=2,
    created_at="2026-07-29T00:00:00.000Z",
)


class FakeOutboxStore:
    def __init__(self, events: list[OutboxEvent]) -> None:
        self.events = events
        self.claim_calls: list[tuple[Sequence[str], int, int]] = []
        self.completed: list[OutboxEvent] = []
        self.failed: list[tuple[OutboxEvent, object | None, int, int]] = []

    def claim(
        self,
        topics: Sequence[str],
        limit: int,
        lease_seconds: int,
    ) -> list[OutboxEvent]:
        self.claim_calls.append((topics, limit, lease_seconds))
        return self.events

    def renew(self, event: OutboxEvent, lease_seconds: int) -> bool:
        del event, lease_seconds
        return True

    def complete(self, event: OutboxEvent) -> bool:
        self.completed.append(event)
        return True

    def fail(
        self,
        event: OutboxEvent,
        error: object | None,
        retry_delay_seconds: int,
        attempt_limit: int,
    ) -> bool:
        self.failed.append((event, error, retry_delay_seconds, attempt_limit))
        return True


@dataclass(frozen=True)
class FakeHandler:
    topics: Sequence[str]
    callback: Any

    def handle(self, event: OutboxEvent) -> None:
        self.callback(event)


class FakeClickHouseResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.column_names: Sequence[str] = tuple(rows[0]) if rows else ()
        self.result_rows: Sequence[Sequence[Any]] = [tuple(row.values()) for row in rows]


class FakeClickHouseClient:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.inserts: list[tuple[str, Sequence[Sequence[Any]], Sequence[str]]] = []
        self.queries: list[str] = []
        self.query_parameters: list[dict[str, Any]] = []
        self.query_rows = [
            {
                "key": "00000000-0000-0000-0000-000000000007",
                "total_spend": "12.5",
                "entry_count": "2",
            }
        ]

    def command(self, query: str) -> None:
        self.commands.append(query)

    def insert(
        self,
        table: str,
        data: Sequence[Sequence[Any]],
        *,
        column_names: Sequence[str],
    ) -> None:
        self.inserts.append((table, data, column_names))

    def query(
        self,
        query: str,
        *,
        parameters: dict[str, Any] | None = None,
    ) -> FakeClickHouseResult:
        assert query
        assert parameters is not None
        self.queries.append(query)
        self.query_parameters.append(parameters)
        return FakeClickHouseResult(self.query_rows)


class FinancialAnalyticsClickHouseClient(FakeClickHouseClient):
    def query(
        self,
        query: str,
        *,
        parameters: dict[str, Any] | None = None,
    ) -> FakeClickHouseResult:
        assert parameters is not None
        self.queries.append(query)
        if "AS usage_id" in query:
            rows = [
                {
                    "usage_id": f"00000000-0000-0000-0000-00000000004{index}",
                    "account_id": "00000000-0000-0000-0000-000000000006",
                    "operation": "completion",
                    "requested": "7.5",
                    "charged": "6.25",
                    "allowance_requested": "1.25",
                    "allowance_covered": "1.25",
                    "billing_disposition": "record_only" if index == 9 else "billable",
                    "feature": "chat",
                    "model": "gpt-5",
                    "region": "in",
                    "usage_event_at": f"2026-07-2{index} 12:00:00.000000",
                    "idempotency_key": f"usage:{index}",
                    "metadata": {"trace_id": f"trace-{index}"},
                    "created_at": f"2026-07-2{index} 12:00:01.000000",
                }
                for index in (9, 8)
            ]
        elif "uniqExact(subject_id)" in query:
            rows = [{"total_spend": "12.5", "active_users": "2"}]
        elif "formatDateTime(toStartOfDay" in query:
            rows = [{"key": "2026-07-29", "total_spend": "12.5", "entry_count": "2"}]
        elif "coalesce(model" in query:
            rows = [{"key": "gpt-5", "total_spend": "12.5", "entry_count": "2"}]
        else:
            rows = [
                {
                    "key": "00000000-0000-0000-0000-000000000007",
                    "total_spend": "12.5",
                    "entry_count": "2",
                }
            ]
        return FakeClickHouseResult(rows)


class FakePool:
    def __init__(self) -> None:
        self.closeall = Mock()

    def getconn(self) -> Any:
        class Cursor:
            description = None

            def __enter__(self) -> Any:
                return self

            def __exit__(self, *_args: Any) -> None:
                pass

            def execute(self, query: str, _params: Any = None) -> None:
                if not any(
                    part in query
                    for part in (
                        "SET LOCAL ROLE",
                        "bind_tenant_context",
                        "SET LOCAL search_path",
                        "check_usage_backend",
                    )
                ):
                    raise AssertionError(f"unexpected PostgreSQL query: {query}")

        class Connection:
            autocommit = False

            def cursor(self, **_kwargs: Any) -> Any:
                return Cursor()

            def commit(self) -> None:
                pass

            def rollback(self) -> None:
                pass

        return Connection()

    def putconn(self, conn: Any = None, key: Any = None, close: bool = False) -> None:
        del conn, key, close
        return None


def _usage_export() -> UsageChargeExport:
    return UsageChargeExport(
        tenant_id=TENANT_ID,
        charge_id="00000000-0000-0000-0000-000000000042",
        account_id="00000000-0000-0000-0000-000000000006",
        subject_id="00000000-0000-0000-0000-000000000007",
        operation="generate",
        feature="chat",
        model="gpt",
        region=None,
        measures={"tokens": 10},
        dimensions={"workspace": "one"},
        metadata={"accounting_context": {"source": "openrouter"}},
        requested="15.000000",
        charged="12.500000",
        allowance_requested="2.500000",
        allowance_covered="2.500000",
        catalog_revision_id=None,
        plan_id=None,
        rate_card_key="standard",
        pricing_snapshot={},
        ledger_entry_id=None,
        correction_of_charge_id=None,
        idempotency_key="job:42",
        request_digest="\\x1234",
        event_at="2026-07-29T12:00:00.000Z",
        created_at="2026-07-29T12:00:00.000Z",
    )


def test_outbox_worker_claims_registered_topics_and_acknowledges() -> None:
    store = FakeOutboxStore([OUTBOX_EVENT])
    handled: list[OutboxEvent] = []
    worker = OutboxWorker(
        store,
        [FakeHandler(("usage.charge_recorded", "usage.charge_recorded"), handled.append)],
    )

    assert worker.run_once() == OutboxRunResult(claimed=1, delivered=1, failed=0, claim_lost=0)
    assert store.claim_calls == [(["usage.charge_recorded"], 4, 60)]
    assert handled == [OUTBOX_EVENT]
    assert store.completed == [OUTBOX_EVENT]
    assert store.failed == []


def test_concurrent_outbox_stops_wait_for_active_dispatch() -> None:
    entered = threading.Event()
    release = threading.Event()
    completed = [threading.Event(), threading.Event()]
    store = FakeOutboxStore([OUTBOX_EVENT])

    def handle(_event: OutboxEvent) -> None:
        entered.set()
        assert release.wait(5)

    worker = OutboxWorker(
        store, [FakeHandler(("usage.charge_recorded",), handle)], OutboxWorkerOptions(batch_size=2, concurrency=1)
    )
    run = threading.Thread(target=worker.run_once)
    run.start()
    assert entered.wait(5)
    stops = [threading.Thread(target=lambda done=done: (worker.stop(), done.set())) for done in completed]
    for stop in stops:
        stop.start()
    try:
        assert not completed[0].wait(0.05)
        assert not completed[1].wait(0.05)
    finally:
        release.set()
        run.join(5)
        for stop in stops:
            stop.join(5)
    assert all(done.is_set() for done in completed)
    assert len(store.claim_calls) == 1


@pytest.mark.parametrize("topics", [("x" * 256,), tuple(str(index) for index in range(65))])
def test_worker_rejects_topics_outside_postgres_limits(topics: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="topics"):
        OutboxWorker(FakeOutboxStore([]), [FakeHandler(topics, lambda _: None)])


def test_started_worker_cannot_restart_after_stop() -> None:
    worker = OutboxWorker(FakeOutboxStore([]), [FakeHandler(("usage",), lambda _: None)])
    worker.start()
    worker.stop()
    with pytest.raises(RuntimeError, match="restarted"):
        worker.start()


def test_runtime_and_worker_options_reject_coerced_or_non_finite_values() -> None:
    with pytest.raises(ValueError, match="batch_size"):
        OutboxWorkerOptions(batch_size=True)
    with pytest.raises(ValueError, match="retry_delay_seconds"):
        BursarRuntimeStartOptions(retry_delay_seconds=float("nan"))
    with pytest.raises(ValueError, match="retry_delay_seconds"):
        BursarRuntimeStartOptions(retry_delay_seconds=5.1)
    with pytest.raises(ValueError, match="should_retry"):
        BursarRuntimeStartOptions(should_retry=cast(Any, "yes"))
    with pytest.raises(ValueError, match="on_error"):
        OutboxWorkerOptions(on_error=cast(Any, 42))


def test_outbox_worker_releases_failure_with_bounded_backoff() -> None:
    store = FakeOutboxStore([OUTBOX_EVENT])

    def fail_handler(_event: OutboxEvent) -> None:
        msg = "ClickHouse unavailable"
        raise RuntimeError(msg)

    worker = OutboxWorker(
        store,
        [FakeHandler(("usage.charge_recorded",), fail_handler)],
        OutboxWorkerOptions(
            retry_delay_seconds=5,
            max_retry_delay_seconds=20,
            attempt_limit=7,
        ),
    )

    assert worker.run_once() == OutboxRunResult(claimed=1, delivered=0, failed=1, claim_lost=0)
    assert store.completed == []
    assert store.failed == [
        (
            OUTBOX_EVENT,
            "outbox_delivery_failed:RuntimeError",
            10,
            7,
        )
    ]


def test_outbox_worker_normalizes_failure_diagnostics() -> None:
    store = FakeOutboxStore([OUTBOX_EVENT])

    def fail_handler(_event: OutboxEvent) -> None:
        raise RuntimeError("  failed\x00delivery  ")

    worker = OutboxWorker(
        store,
        [FakeHandler(("usage.charge_recorded",), fail_handler)],
    )

    assert worker.run_once() == OutboxRunResult(claimed=1, delivered=0, failed=1, claim_lost=0)
    assert store.failed[0][1] == "outbox_delivery_failed:RuntimeError"


def test_s3_archive_uses_deterministic_key_and_preserves_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Mock()
    client.put_object.return_value = {"VersionId": "v1"}
    boto3_client = Mock(return_value=client)
    boto3 = ModuleType("boto3")
    boto3.client = boto3_client  # type: ignore[attr-defined]
    botocore = ModuleType("botocore")
    botocore_config = ModuleType("botocore.config")
    botocore_config.Config = Mock  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "botocore", botocore)
    monkeypatch.setitem(sys.modules, "botocore.config", botocore_config)
    archive = S3BillingArchive(
        S3BillingArchiveOptions(
            bucket="billing-archive",
            region="us-east-1",
            credentials=S3Credentials(
                access_key_id="access-key",
                secret_access_key="secret-key",
            ),
            prefix="/tenant-a/",
        )
    )
    result = archive.archive(
        BillingEventPayloadExport(
            tenant_id=TENANT_ID,
            event_id="00000000-0000-0000-0000-000000000001",
            provider="stripe",
            provider_environment="live",
            provider_event_id="evt_1",
            event_type="invoice.paid",
            status="completed",
            received_at="2026-07-29T12:30:00.000Z",
            completed_at="2026-07-29T12:30:01.000Z",
            envelope={"id": "evt_1", "data": {"amount": 1200}},
            object_key=None,
            object_version=None,
            archived_at=None,
        )
    )

    assert result.key == (
        "tenant-a/tenants/00000000-0000-0000-0000-000000000001/"
        "billing-events/2026/07/29/00000000-0000-0000-0000-000000000001.json"
    )
    assert result.version_id == "v1"
    boto3_client.assert_called_once()
    request = client.put_object.call_args.kwargs
    assert request["Bucket"] == "billing-archive"
    assert request["ContentType"] == "application/json"
    assert json.loads(request["Body"])["envelope"] == {
        "id": "evt_1",
        "data": {"amount": 1200},
    }
    archive.close()
    client.close.assert_called_once_with()


def test_clickhouse_writes_projection_and_serves_analytics() -> None:
    client = FakeClickHouseClient()
    store = ClickHouseUsageStore(
        ClickHouseUsageStoreOptions(
            client=client,
            tenant_id=UUID(TENANT_ID),
            create_table=False,
        )
    )
    usage = _usage_export()

    store.write_usage(usage, "99")
    table, rows, columns = client.inserts[0]
    projected = dict(zip(columns, rows[0], strict=True))
    assert table == "bursar_usage_events"
    assert str(projected["tenant_id"]) == TENANT_ID
    assert projected["outbox_event_id"] == 99
    assert str(projected["charge_id"]) == usage.charge_id
    assert str(projected["charged"]) == usage.charged
    assert json.loads(str(projected["metadata"])) == usage.metadata

    analytics = store.spend_by_user(
        datetime(2026, 7, 1, tzinfo=UTC),
        datetime(2026, 8, 1, tzinfo=UTC),
    )
    assert analytics[0].user_id == usage.subject_id
    assert str(analytics[0].total_spend) == "12.5"
    assert analytics[0].entry_count == 2
    assert "billing_disposition = 'billable'" in client.queries[-1]


def test_clickhouse_rejects_usage_timestamps_without_a_timezone() -> None:
    client = FakeClickHouseClient()
    store = ClickHouseUsageStore(
        ClickHouseUsageStoreOptions(
            client=client,
            tenant_id=UUID(TENANT_ID),
            create_table=False,
        )
    )

    with pytest.raises(ValueError, match="Invalid usage timestamp"):
        store.write_usage(
            _usage_export().model_copy(update={"event_at": "2026-07-29T12:00:00"}),
            "99",
        )


def test_clickhouse_serves_usage_history_with_a_cursor() -> None:
    client = FakeClickHouseClient()
    client.query_rows = [
        {
            "usage_id": "00000000-0000-0000-0000-000000000042",
            "account_id": "00000000-0000-0000-0000-000000000006",
            "operation": "completion",
            "requested": "15.000000",
            "charged": "12.500000",
            "allowance_requested": "2.500000",
            "allowance_covered": "2.500000",
            "feature": "chat",
            "model": "gpt",
            "region": None,
            "usage_event_at": "2026-07-29 12:00:00.000000",
            "idempotency_key": "job:42",
            "metadata": '{"trace_id":"trace-42"}',
            "created_at": "2026-07-29 12:00:00.000000",
        }
    ]
    store = ClickHouseUsageStore(
        ClickHouseUsageStoreOptions(
            client=client,
            tenant_id=UUID(TENANT_ID),
            create_table=False,
        )
    )

    page = store.list_usage_charges(
        "00000000-0000-0000-0000-000000000007",
        limit=10,
        include_record_only=False,
    )

    assert page.next_cursor is None
    assert page.items[0].usage_id == _usage_export().charge_id
    assert page.items[0].metadata == {"trace_id": "trace-42"}
    assert str(page.items[0].charged) == "12.500000"
    assert "billing_disposition = 'billable'" in client.queries[-1]


def test_clickhouse_financial_analytics_and_cursor_contract() -> None:
    client = FinancialAnalyticsClickHouseClient()
    store = ClickHouseUsageStore(
        ClickHouseUsageStoreOptions(
            client=client,
            tenant_id=UUID(TENANT_ID),
            create_table=False,
        )
    )
    start = datetime(2026, 7, 1, tzinfo=UTC)
    end = datetime(2026, 8, 1, tzinfo=UTC)

    assert store.spend_by_model(start, end)[0].model == "gpt-5"
    top_user = store.top_users(1, start, end)[0]
    assert top_user.user_id is not None
    assert top_user.user_id.endswith("0007")
    assert store.daily_spend(start, end)[0].date == "2026-07-29"
    aggregate = store.aggregate_stats(start, end)
    assert str(aggregate.total_credits_consumed) == "12.5"
    assert aggregate.active_users == 2
    assert str(aggregate.avg_daily_spend) == str(aggregate.total_credits_consumed / 31)
    assert aggregate.top_model == "gpt-5"
    assert aggregate.top_user is not None
    assert aggregate.top_user.endswith("0007")

    first_page = store.list_usage_charges(
        "00000000-0000-0000-0000-000000000007",
        start,
        end,
        limit=1,
    )
    assert len(first_page.items) == 1
    assert first_page.items[0].billing_disposition == "record_only"
    assert first_page.items[0].metadata == {"trace_id": "trace-9"}
    assert first_page.next_cursor is not None

    store.list_usage_charges(
        "00000000-0000-0000-0000-000000000007",
        limit=1,
        cursor=first_page.next_cursor,
        include_record_only=False,
    )
    assert "cursor_event_at" in client.queries[-1]
    assert "billing_disposition = 'billable'" in client.queries[-1]


def test_runtime_postgres_only_has_no_worker_or_external_dependency() -> None:
    pool = FakePool()
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(
            postgres=pool,
            operator_postgres=FakePool(),
            tenant_id=UUID("00000000-0000-0000-0000-000000000001"),
            provider_environment="test",
        )
    )

    assert runtime.worker is None
    assert runtime.outbox_recovery is not None
    assert runtime.clickhouse is None
    assert runtime.s3 is None
    runtime.start(BursarRuntimeStartOptions(load_catalog=False))
    assert runtime.flush() == OutboxRunResult(claimed=0, delivered=0, failed=0, claim_lost=0)
    runtime.close()
    pool.closeall.assert_not_called()


def test_runtime_requires_a_separate_operator_connection() -> None:
    pool = FakePool()
    with pytest.raises(ValueError, match="postgres and operator_postgres must use distinct connections"):
        create_bursar_runtime(
            BursarRuntimeOptions(
                postgres=pool,
                operator_postgres=pool,
                tenant_id=UUID(TENANT_ID),
                provider_environment="test",
            )
        )

    with pytest.raises(ValueError, match="operator_postgres connection string must not be empty"):
        create_bursar_runtime(
            BursarRuntimeOptions(
                postgres=pool,
                operator_postgres="   ",
                tenant_id=UUID(TENANT_ID),
                provider_environment="test",
            )
        )


def test_runtime_retries_a_catalog_that_has_not_been_published_yet() -> None:
    pool = FakePool()
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(
            postgres=pool,
            operator_postgres=FakePool(),
            tenant_id=UUID(TENANT_ID),
            provider_environment="test",
        )
    )
    load_catalog = Mock(side_effect=[CatalogNotLoadedError("catalog pending"), None])
    runtime.bursar.catalog.load = load_catalog

    runtime.start(
        BursarRuntimeStartOptions(
            load_catalog=True,
            max_attempts=2,
            retry_delay_seconds=0,
        )
    )

    assert load_catalog.call_count == 2
    assert runtime.health().started is True
    runtime.close()


def test_runtime_loads_catalog_by_default() -> None:
    pool = FakePool()
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(
            postgres=pool,
            operator_postgres=FakePool(),
            tenant_id=UUID(TENANT_ID),
            provider_environment="test",
        )
    )
    runtime.bursar.catalog.load = Mock()

    runtime.start()

    runtime.bursar.catalog.load.assert_called_once_with()
    runtime.close()


@pytest.mark.parametrize("with_operator", [False, True])
def test_runtime_verifies_normalized_tenant_slug(with_operator: bool) -> None:
    pool = FakePool()
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(
            postgres=pool,
            operator_postgres=FakePool() if with_operator else None,
            tenant_id=UUID(TENANT_ID),
            provider_environment="test",
            tenant_slug=" Zonastery ",
        )
    )
    runtime.credit_store._client.query = Mock(return_value=[{"matches": True}])
    runtime._query = Mock(return_value=[{"tenant_id": TENANT_ID}])

    runtime.start(BursarRuntimeStartOptions(load_catalog=False))

    runtime.credit_store._client.query.assert_called_once_with(
        "SELECT bursar.check_usage_backend(%s), bursar.tenant_slug_matches(%s) AS matches",
        ("postgres", "zonastery"),
    )
    if with_operator:
        runtime._query.assert_called_once_with(
            "SELECT bursar.resolve_active_tenant_for_trigger(%s)::text AS tenant_id", ["zonastery"]
        )
    else:
        runtime._query.assert_not_called()
    runtime.close()


def test_runtime_rejects_operator_tenant_slug_mismatch() -> None:
    pool = FakePool()
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(
            postgres=pool,
            operator_postgres=FakePool(),
            tenant_id=UUID(TENANT_ID),
            provider_environment="test",
            tenant_slug="zonastery",
        )
    )
    runtime.credit_store._client.query = Mock(return_value=[{"matches": True}])
    runtime._query = Mock(return_value=[{"tenant_id": "00000000-0000-0000-0000-000000000002"}])

    with pytest.raises(ConfigError, match="resolves to a different tenant ID"):
        runtime.start(BursarRuntimeStartOptions(load_catalog=False))
    runtime.close()


def test_runtime_routes_analytics_through_clickhouse_without_changing_store() -> None:
    pool = FakePool()
    client = FakeClickHouseClient()
    client.query_rows = [
        {
            "key": "00000000-0000-0000-0000-000000000009",
            "total_spend": "4",
            "entry_count": "1",
        }
    ]
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(
            postgres=pool,
            operator_postgres=FakePool(),
            tenant_id=UUID("00000000-0000-0000-0000-000000000001"),
            provider_environment="test",
            clickhouse=ClickHouseUsageStoreOptions(
                client=client,
                tenant_id=UUID(TENANT_ID),
                create_table=False,
            ),
            outbox=False,
        )
    )

    rows = runtime.bursar.credits.spend_by_user(
        datetime(2026, 7, 1, tzinfo=UTC),
        datetime(2026, 8, 1, tzinfo=UTC),
    )
    assert str(rows[0].total_spend) == "4"
    runtime.close()
    pool.closeall.assert_not_called()


def test_runtime_routes_usage_history_through_clickhouse() -> None:
    pool = FakePool()
    client = FakeClickHouseClient()
    client.query_rows = [
        {
            "usage_id": "00000000-0000-0000-0000-000000000042",
            "account_id": "00000000-0000-0000-0000-000000000006",
            "operation": "completion",
            "requested": "15.000000",
            "charged": "12.500000",
            "allowance_requested": "2.500000",
            "allowance_covered": "2.500000",
            "feature": "chat",
            "model": "gpt",
            "region": None,
            "usage_event_at": "2026-07-29 12:00:00.000000",
            "idempotency_key": "job:42",
            "metadata": '{"trace_id":"trace-42"}',
            "created_at": "2026-07-29 12:00:00.000000",
        }
    ]
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(
            postgres=pool,
            operator_postgres=FakePool(),
            tenant_id=UUID(TENANT_ID),
            provider_environment="test",
            clickhouse=ClickHouseUsageStoreOptions(
                client=client,
                tenant_id=UUID(TENANT_ID),
                create_table=False,
            ),
            outbox=False,
        )
    )

    page = runtime.bursar.credits.list_usage_charges(
        "00000000-0000-0000-0000-000000000007",
        limit=10,
    )

    assert page.items[0].metadata == {"trace_id": "trace-42"}
    user_id = "00000000-0000-0000-0000-000000000007"
    charges = runtime.bursar.credits.list_usage_charges_by_reference(
        user_id, reference_type="chat", reference_ids=["a'1", "b", "b"]
    )
    assert charges == page.items
    query = client.queries[-1]
    assert "tenant_id = {tenant_id:UUID}" in query and "subject_id = {subject_id:UUID}" in query
    assert "billing_disposition = 'billable'" in query and "LIMIT" not in query
    assert "referenceType" in query and "referenceId" in query
    assert "{reference_type:String}" in query and "{reference_ids:Array(String)}" in query
    assert "a'1" not in query
    assert client.query_parameters[-1] == {
        "tenant_id": TENANT_ID,
        "subject_id": user_id,
        "reference_type": "chat",
        "reference_ids": ["a'1", "b"],
    }
    runtime.close()
    pool.closeall.assert_not_called()

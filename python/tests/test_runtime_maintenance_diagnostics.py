from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock
from uuid import UUID

import pytest

from bursar.errors import ConfigError
from bursar.storage.adapters.clickhouse import ClickHouseUsageStore, ClickHouseUsageStoreOptions
from bursar.storage.diagnostics import (
    CatalogRevisionSnapshot,
    OutboxStatusSnapshot,
    RuntimeDiagnosticsOperations,
    RuntimeDiagnosticsTracker,
    RuntimeStateInput,
)
from bursar.storage.maintenance import BursarMaintenance
from bursar.storage.ports import OutboxStats
from bursar.storage.postgres_repository import PostgresStorageRepository
from bursar.storage.runtime import (
    BursarRuntimeOptions,
    BursarRuntimeStartOptions,
    UsageAnalyticsSink,
    create_bursar_runtime,
)

TENANT_ID = UUID("00000000-0000-0000-0000-000000000001")


@pytest.mark.parametrize("operator", [False, True])
def test_maintenance_calls_the_right_rpc(operator: bool) -> None:
    query = Mock(
        return_value=[
            {
                "maintenance_result": {
                    "status": "completed",
                    "has_more": True,
                    "counts": {"expired_leases": 7},
                    "errors": [],
                }
            }
        ]
    )
    result = BursarMaintenance(query, operator=operator).run_once(7)
    expected = "run_maintenance" if operator else "run_tenant_maintenance"
    query.assert_called_once_with(f"SELECT bursar.{expected}(%s) AS maintenance_result", [7])
    assert result.status == "completed"
    assert result.has_more
    assert result.counts.expired_leases == 7


def test_maintenance_propagates_database_failure() -> None:
    query = Mock(side_effect=RuntimeError("failure"))
    with pytest.raises(RuntimeError, match="failure"):
        BursarMaintenance(query).run_once()


def test_maintenance_validates_limit_and_busy() -> None:
    query = Mock(return_value=[{"maintenance_result": {"status": "busy"}}])
    maintenance = BursarMaintenance(query, operator=True)
    assert maintenance.run_once().status == "busy"
    for limit in (0, 1001, True):
        with pytest.raises(ValueError, match="limit"):
            maintenance.run_once(limit)


@pytest.mark.parametrize(
    "field,value",
    [
        ("has_more", "true"),
        ("has_more", 1),
        ("counts", {"expired_leases": True}),
        ("counts", {"expired_leases": "7"}),
        ("counts", {"expired_leases": 9007199254740992}),
    ],
)
def test_maintenance_rejects_coerced_or_unsafe_result_values(field: str, value: object) -> None:
    query = Mock(return_value=[{"maintenance_result": {"status": "completed", field: value}}])
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        BursarMaintenance(query).run_once()


def test_diagnostics_state_is_local_and_active_check_forwards_bound() -> None:
    check_postgres = Mock()
    get_catalog_revision = Mock(return_value=CatalogRevisionSnapshot(id="revision-id", version=4))
    get_outbox_status = Mock(
        return_value=OutboxStatusSnapshot(
            pending_count=2,
            processing_count=1,
            delivered_count=5,
            dead_letter_count=0,
            oldest_pending_at="2026-08-10T00:00:00+00:00",
        )
    )
    tracker = RuntimeDiagnosticsTracker(
        RuntimeDiagnosticsOperations(
            check_postgres=check_postgres,
            get_catalog_revision=get_catalog_revision,
            get_outbox_status=get_outbox_status,
        ),
        worker_configured=True,
    )
    state_input = RuntimeStateInput(started=True, closed=False, catalog_loaded=True)

    state = tracker.state(state_input)

    assert state.ready is False
    assert state.financial_ready is True
    assert state.projection_ready is False
    assert state.degraded is True
    assert state.worker.lifecycle == "not_started"
    check_postgres.assert_not_called()
    get_catalog_revision.assert_not_called()
    get_outbox_status.assert_not_called()

    tracker.mark_worker_started()
    diagnostics = tracker.check_dependencies(
        state_input,
    )
    assert diagnostics.ready is True
    assert diagnostics.financial_ready is True
    assert diagnostics.projection_ready is True
    assert diagnostics.degraded is False
    assert diagnostics.catalog.current_revision == 4
    assert diagnostics.outbox.snapshot is not None
    assert diagnostics.outbox.snapshot.pending_count == 2
    get_outbox_status.assert_called_once_with()


def test_diagnostics_separates_projection_degradation_from_financial_readiness() -> None:
    tracker = RuntimeDiagnosticsTracker(
        RuntimeDiagnosticsOperations(
            check_postgres=lambda: None,
            get_catalog_revision=lambda: CatalogRevisionSnapshot(id="revision-id", version=4),
            get_outbox_status=lambda: OutboxStatusSnapshot(
                pending_count=0,
                processing_count=0,
                delivered_count=5,
                dead_letter_count=1,
                oldest_pending_at=None,
            ),
        ),
        worker_configured=True,
    )
    tracker.mark_worker_started()

    diagnostics = tracker.check_dependencies(RuntimeStateInput(started=True, closed=False, catalog_loaded=True))

    assert diagnostics.ready is False
    assert diagnostics.financial_ready is True
    assert diagnostics.projection_ready is False
    assert diagnostics.degraded is True
    assert diagnostics.outbox.snapshot is not None
    assert diagnostics.outbox.snapshot.dead_letter_count == 1

    def fail_outbox() -> OutboxStatusSnapshot:
        raise RuntimeError("private outbox failure")

    unavailable = RuntimeDiagnosticsTracker(
        RuntimeDiagnosticsOperations(
            check_postgres=lambda: None,
            get_catalog_revision=lambda: CatalogRevisionSnapshot(id="revision-id", version=4),
            get_outbox_status=fail_outbox,
        ),
        worker_configured=True,
    )
    unavailable.mark_worker_started()
    failed = unavailable.check_dependencies(RuntimeStateInput(started=True, closed=False, catalog_loaded=True))
    assert failed.financial_ready is True
    assert failed.projection_ready is False
    assert failed.degraded is True
    assert failed.outbox.status == "error"
    assert failed.outbox.error == "outbox_check_failed:RuntimeError"


def test_diagnostics_do_not_expose_active_check_exception_messages() -> None:
    def fail() -> None:
        raise RuntimeError("postgresql://user:secret@example.invalid/customer-42")

    tracker = RuntimeDiagnosticsTracker(
        RuntimeDiagnosticsOperations(
            check_postgres=fail,
            get_catalog_revision=lambda: None,
        ),
        worker_configured=False,
    )

    diagnostics = tracker.check_dependencies(RuntimeStateInput(started=True, closed=False, catalog_loaded=True))

    assert diagnostics.postgres.error == "postgres_check_failed:RuntimeError"
    assert "secret" not in (diagnostics.postgres.error or "")


def test_runtime_rejects_prebuilt_usage_store_for_another_tenant() -> None:
    client = Mock()
    usage = ClickHouseUsageStore(ClickHouseUsageStoreOptions(client=client, tenant_id=UUID(int=2)))
    with pytest.raises(ValueError, match="tenant_id must match"):
        create_bursar_runtime(
            BursarRuntimeOptions(
                postgres=_Pool(), tenant_id=TENANT_ID, provider_environment="test", clickhouse=usage, outbox=False
            )
        )
    assert not client.mock_calls


def test_runtime_context_closes_on_failed_start(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(postgres=_Pool(), tenant_id=TENANT_ID, provider_environment="test")
    )
    monkeypatch.setattr(runtime.bursar.catalog, "load", Mock(side_effect=RuntimeError("catalog unavailable")))
    with pytest.raises(RuntimeError, match="catalog unavailable"), runtime:
        pytest.fail("unavailable catalog accepted")
    assert runtime.health().closed


def test_runtime_validates_projection_schema_before_startup_completes() -> None:
    order: list[str] = []
    clickhouse = cast(
        UsageAnalyticsSink,
        SimpleNamespace(
            tenant_id=TENANT_ID,
            list_usage_charges=Mock(),
            initialize=lambda: order.append("initialize"),
            check_schema_compatibility=lambda: order.append("check"),
            write_usage=lambda _event, _outbox_event_id: None,
            spend_by_user=lambda _start, _end: [],
            spend_by_model=lambda _start, _end: [],
            top_users=lambda _limit, _start, _end: [],
            daily_spend=lambda _start, _end: [],
            aggregate_stats=lambda _start, _end: None,
        ),
    )
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(
            postgres=_Pool(),
            operator_postgres=_Pool(),
            tenant_id=TENANT_ID,
            provider_environment="test",
            clickhouse=clickhouse,
            outbox=False,
        )
    )

    runtime.start(BursarRuntimeStartOptions(load_catalog=False))

    assert order == ["initialize", "check"]
    assert runtime.health().started is True
    runtime.close()


class _Cursor:
    def __init__(self) -> None:
        self.description: object | None = None
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, _params: Any = None) -> None:
        if "SELECT 1 AS bursar_reachable" in sql:
            self.description = object()
            self._rows = [{"bursar_reachable": 1}]
        else:
            self.description = None
            self._rows = []

    def fetchall(self) -> list[dict[str, Any]]:
        return self._rows


class _Connection:
    autocommit = False

    def __init__(self) -> None:
        self.cursor_instance = _Cursor()
        self.commit = Mock()
        self.rollback = Mock()

    def cursor(self, **_kwargs: Any) -> _Cursor:
        return self.cursor_instance


class _Pool:
    def __init__(self) -> None:
        self.connection = _Connection()
        self.getconn = Mock(return_value=self.connection)
        self.putconn = Mock()
        self.closeall = Mock()


def test_tenant_only_runtime_checks_tenant_pool_and_reports_operator_unsupported() -> None:
    pool = _Pool()
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(postgres=pool, tenant_id=TENANT_ID, provider_environment="test")
    )
    runtime.start(BursarRuntimeStartOptions(load_catalog=False))
    with pytest.raises(Exception, match="operator_postgres"):
        _ = runtime.outbox_recovery
    assert runtime.check_dependencies().outbox.status == "unsupported"
    assert pool.getconn.call_count > 0
    runtime.close()
    pool.closeall.assert_not_called()


def test_tenant_only_runtime_rejects_missing_slug_check_result() -> None:
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(postgres=_Pool(), tenant_id=TENANT_ID, provider_environment="test", tenant_slug="tenant")
    )
    with pytest.raises(ConfigError, match="tenant slug"):
        runtime.start(BursarRuntimeStartOptions(load_catalog=False))
    assert not runtime.health().started
    runtime.close()


def test_tenant_only_external_archive_requires_outbox_disabled() -> None:
    archive = SimpleNamespace(archive=lambda _event: None)
    options = {"postgres": _Pool(), "tenant_id": TENANT_ID, "provider_environment": "test", "s3": archive}
    with pytest.raises(ValueError, match="operator_postgres"):
        create_bursar_runtime(BursarRuntimeOptions(**options))
    runtime = create_bursar_runtime(BursarRuntimeOptions(**options, outbox=False))
    runtime.start(BursarRuntimeStartOptions(load_catalog=False))
    assert runtime.worker is None
    runtime.close()


def test_runtime_owns_facades_and_reads_exact_stats(monkeypatch: Any) -> None:
    stats = Mock(
        return_value=OutboxStats(
            pending_count=3,
            processing_count=0,
            delivered_count=9,
            dead_letter_count=1,
            oldest_pending_at=None,
        )
    )

    monkeypatch.setattr(PostgresStorageRepository, "stats", stats, raising=False)
    pool = _Pool()
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(
            postgres=pool,
            operator_postgres=_Pool(),
            tenant_id=TENANT_ID,
            provider_environment="test",
        )
    )
    get_active = Mock(return_value=SimpleNamespace(id="revision-id", version=5))
    runtime.bursar.catalog.get_active = get_active

    assert isinstance(runtime.maintenance, BursarMaintenance)
    runtime.state()
    pool.getconn.assert_not_called()
    get_active.assert_not_called()

    diagnostics = runtime.check_dependencies()

    assert diagnostics.outbox.status == "ok"
    assert diagnostics.outbox.snapshot is not None
    assert diagnostics.outbox.snapshot.dead_letter_count == 1
    stats.assert_called_once_with()
    runtime.close()
    pool.closeall.assert_not_called()

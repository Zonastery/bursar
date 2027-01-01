"""Real-database checks for the unified maintenance entry points."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from bursar import __main__ as cli
from bursar.credits.service_types import ReserveOptions
from bursar.providers.types import ProviderEnvironment
from bursar.storage import BursarRuntimeOptions, create_bursar_runtime
from tests.conftest import TEST_TENANT_ID
from tests.test_billing_integration import PRICING_DICT
from tests.test_sql_storage_lifecycle import _create_managed_partition
from tests.test_store_integration import CONFIG

pytestmark = pytest.mark.integration


def _fetch(cursor: psycopg2.extensions.cursor) -> tuple[Any, ...]:
    row = cursor.fetchone()
    assert row is not None
    return row


def _seed(pg_database_url: str, tenant: str, environment: ProviderEnvironment) -> None:
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(postgres=pg_database_url, tenant_id=UUID(tenant), provider_environment=environment)
    )
    try:
        config = deepcopy(CONFIG)
        config["plans"]["free"] = {"display_name": "Free", "rank": 1, "rate_card": "standard"}
        commerce = deepcopy(PRICING_DICT["commerce"])
        commerce["offers"] = {"pro_monthly": commerce["offers"]["pro_monthly"]}
        config["commerce"] = commerce
        runtime.credit_store.publish_and_activate_catalog(config)
        runtime.bursar.catalog.load()
        credits = runtime.bursar.credits
        lease_user, lot_user = str(uuid4()), str(uuid4())
        credits.add_credits(lease_user, Decimal("5"), idempotency_key="fund")
        lease = credits.reserve(lease_user, Decimal("2"), ReserveOptions(idempotency_key="hold", ttl=60))
        lot = credits.add_credits(
            lot_user,
            Decimal("3"),
            bucket="grant",
            expires_at=datetime.now(UTC) + timedelta(days=1),
            idempotency_key="lot",
        )
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT set_config('bursar.tenant_id', %s, true)", (tenant,))
            cursor.execute("SELECT set_config('bursar.provider_environment', %s, true)", (environment,))
            cursor.execute("SELECT set_config('bursar.mutation_context', 'internal', true)")
            cursor.execute(
                "UPDATE bursar.credit_leases SET created_at = created_at - interval '2 minutes', "
                "expires_at = now() - interval '1 second' WHERE id = %s",
                (lease.lease_id,),
            )
            cursor.execute(
                "UPDATE bursar.credit_lots SET expires_at = now() - interval '1 second' WHERE source_entry_id = %s",
                (lot.entry_id,),
            )
            plan_user = str(uuid4())
            cursor.execute("SELECT bursar.set_subject_plan(%s, 'pro')", (plan_user,))
            cursor.execute("SELECT bursar.set_subject_plan(%s, 'free', now() + interval '1 day')", (plan_user,))
            cursor.execute(
                "UPDATE bursar.plan_assignment_changes SET effective_at = now() - interval '1 second' "
                "WHERE tenant_id = %s",
                (tenant,),
            )
            cursor.execute(
                "INSERT INTO bursar.billing_subscriptions "
                "(subject_id, provider, provider_subscription_id, offer_id, catalog_revision_id, status, "
                "grace_ends_at, provider_updated_at, status_changed_at) "
                "SELECT %s, 'stripe', 'maintenance-sub', id, catalog_revision_id, 'past_due', "
                "now() - interval '1 minute', now(), now() FROM bursar.catalog_offers "
                "WHERE offer_key = 'pro_monthly' AND tenant_id = %s",
                (lot_user, tenant),
            )
    finally:
        runtime.close()


def _create_tenant(cursor: psycopg2.extensions.cursor, tenant: str, environment: str) -> None:
    cursor.execute("SELECT bursar.create_tenant(%s, %s, NULL, %s)", (tenant, "tenant-" + tenant[-8:], environment))


@pytest.mark.parametrize(
    ("table", "step"),
    [
        ("credit_leases", "expired_leases"),
        ("credit_lots", "expired_credits"),
        ("plan_assignment_changes", "plan_changes"),
        ("billing_subscriptions", "grace_periods"),
    ],
)
def test_operator_isolates_tenants_and_failures(pg_database_url: str, table: str, step: str) -> None:
    second, suspended = str(uuid4()), str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator")
        _create_tenant(cursor, second, "sandbox")
        _create_tenant(cursor, suspended, "live")
    tenants: list[tuple[str, ProviderEnvironment]] = [
        (TEST_TENANT_ID, "test"),
        (second, "sandbox"),
        (suspended, "live"),
    ]
    for tenant, environment in tenants:
        _seed(pg_database_url, tenant, environment)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.set_tenant_status(%s, 'suspended')", (suspended,))
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("""
            CREATE FUNCTION public.maintenance_test_failure() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF OLD.tenant_id = '00000000-0000-0000-0000-000000000001'::uuid THEN
                    RAISE EXCEPTION 'sensitive customer detail' USING ERRCODE = 'P0001';
                END IF;
                RETURN NEW;
            END $$
        """)
        cursor.execute(
            sql.SQL(
                "CREATE TRIGGER maintenance_test_failure BEFORE UPDATE ON bursar.{} "
                "FOR EACH ROW EXECUTE FUNCTION public.maintenance_test_failure()"
            ).format(sql.Identifier(table))
        )
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.run_maintenance(10)")
        result = _fetch(cursor)[0]
        assert result["status"] == "partial"
        for key in ("expired_leases", "expired_credits", "plan_changes", "grace_periods"):
            assert result["counts"][key] == (1 if key == step else 2)
        assert result["errors"] == [{"tenant_id": TEST_TENANT_ID, "step": step, "code": "P0001"}]
        assert "sensitive" not in str(result)
        cursor.execute(
            "SELECT current_setting('bursar.tenant_id', true), current_setting('bursar.provider_environment', true)"
        )
        assert _fetch(cursor) == ("", "")
        connection.rollback()
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.run_maintenance(10)")
        result = _fetch(cursor)[0]
        assert result["status"] == "completed"
        for key in ("expired_leases", "expired_credits", "plan_changes", "grace_periods"):
            assert result["counts"][key] == 2


def test_busy_and_privileges(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as first, psycopg2.connect(pg_database_url) as second:
        with first.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE bursar_operator")
            cursor.execute("SELECT bursar.run_maintenance()")
            assert _fetch(cursor)[0]["status"] == "completed"
        with second.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE bursar_operator")
            cursor.execute("SELECT bursar.run_maintenance()")
            assert _fetch(cursor)[0] == {"status": "busy"}
            cursor.execute(
                "SELECT has_function_privilege('bursar_client', 'bursar.run_maintenance(integer)', 'EXECUTE'), "
                "has_function_privilege('bursar_operator', 'bursar.run_tenant_maintenance(integer)', 'EXECUTE')"
            )
            assert _fetch(cursor) == (False, False)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        for role, function in (
            ("bursar_client", "run_maintenance"),
            ("bursar_operator", "run_tenant_maintenance"),
        ):
            cursor.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
            cursor.execute("SAVEPOINT denied")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute(sql.SQL("SELECT bursar.{}()").format(sql.Identifier(function)))
            cursor.execute("ROLLBACK TO SAVEPOINT denied")
            cursor.execute("RESET ROLE")


def test_scheduled_command_uses_set_only_operator_membership(pg_database_url: str) -> None:
    login = f"bursar_cron_{uuid4().hex}"
    password = uuid4().hex
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD %s NOINHERIT NOSUPERUSER").format(sql.Identifier(login)),
            (password,),
        )
        cursor.execute(
            sql.SQL("GRANT bursar_operator TO {} WITH INHERIT FALSE, SET TRUE").format(sql.Identifier(login))
        )
        cursor.execute("SELECT rolcanlogin, rolinherit, rolsuper FROM pg_roles WHERE rolname = %s", (login,))
        assert _fetch(cursor) == (True, False, False)
    try:
        login_dsn = make_dsn(pg_database_url, user=login, password=password)
        with psycopg2.connect(login_dsn) as connection, connection.cursor() as cursor:
            cursor.execute("SAVEPOINT before_set_role")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute("SELECT bursar.run_maintenance()")
            cursor.execute("ROLLBACK TO SAVEPOINT before_set_role")
            cursor.execute("SET ROLE bursar_operator; SELECT bursar.run_maintenance()")
            assert _fetch(cursor)[0]["status"] == "completed"
    finally:
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(login)))


def test_tenant_runtime_handles_all_tenant_tasks_without_operator(pg_database_url: str) -> None:
    _seed(pg_database_url, TEST_TENANT_ID, "test")
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(postgres=pg_database_url, tenant_id=UUID(TEST_TENANT_ID), provider_environment="test")
    )
    try:
        result = runtime.maintenance.run_once()
        assert result.status == "completed"
        assert result.counts.expired_leases == 1
        assert result.counts.expired_credits == 1
        assert result.counts.plan_changes == 1
        assert result.counts.grace_periods == 1
        assert result.counts.rows_purged == 0
    finally:
        runtime.close()


def test_daily_partitions_and_tenant_limit(pg_database_url: str) -> None:
    _seed(pg_database_url, TEST_TENANT_ID, "test")
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(postgres=pg_database_url, tenant_id=UUID(TEST_TENANT_ID), provider_environment="test")
    )
    try:
        extra_lot = runtime.bursar.credits.add_credits(
            str(uuid4()),
            Decimal("1"),
            bucket="grant",
            expires_at=datetime.now(UTC) + timedelta(days=1),
            idempotency_key="extra-lot",
        )
    finally:
        runtime.close()
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.mutation_context', 'internal', true)")
        cursor.execute(
            "UPDATE bursar.credit_lots SET expires_at = now() - interval '1 second' WHERE source_entry_id = %s",
            (extra_lot.entry_id,),
        )
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.run_maintenance(1)")
        result = _fetch(cursor)[0]
        assert result["status"] == "completed"
        assert result["has_more"]
        assert result["counts"]["expired_leases"] == 1
        assert result["counts"]["expired_credits"] == 1
        assert result["counts"]["plan_changes"] == 1
        assert result["counts"]["grace_periods"] == 1
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT last_partition_maintenance_at FROM bursar.storage_settings")
        first = _fetch(cursor)[0]
        assert first is not None
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.run_maintenance(1)")
        second = _fetch(cursor)[0]
        assert second["counts"]["expired_credits"] == 1
        assert second["has_more"]
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.run_maintenance(1)")
        assert not _fetch(cursor)[0]["has_more"]
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT last_partition_maintenance_at FROM bursar.storage_settings")
        assert _fetch(cursor)[0] == first


def test_rows_purged_excludes_lease_compaction(pg_database_url: str) -> None:
    _seed(pg_database_url, TEST_TENANT_ID, "test")
    runtime = create_bursar_runtime(
        BursarRuntimeOptions(postgres=pg_database_url, tenant_id=UUID(TEST_TENANT_ID), provider_environment="test")
    )
    try:
        assert runtime.maintenance.run_once().status == "completed"
    finally:
        runtime.close()
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL session_replication_role = replica")
        cursor.execute(
            "UPDATE bursar.credit_leases SET metadata = '{\"test\":true}', "
            "updated_at = now() - interval '100 days' WHERE status = 'expired'"
        )
        cursor.execute(
            "INSERT INTO bursar.event_outbox (tenant_id, topic, aggregate_type, aggregate_id, idempotency_key, "
            "created_at) VALUES (%s, 'test', 'test', %s, 'old', now() - interval '100 days')",
            (TEST_TENANT_ID, str(uuid4())),
        )
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.run_maintenance()")
        result = _fetch(cursor)[0]
        assert result["status"] == "completed"
        assert result["counts"]["rows_purged"] == 1
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT metadata FROM bursar.credit_leases WHERE status = 'expired'")
        assert _fetch(cursor)[0] == {}


def test_storage_failure_does_not_prevent_partition_maintenance(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("""
            CREATE FUNCTION public.maintenance_storage_failure() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.last_maintenance_at IS DISTINCT FROM OLD.last_maintenance_at THEN
                    RAISE EXCEPTION 'storage failure' USING ERRCODE = 'P0001';
                END IF;
                RETURN NEW;
            END $$
        """)
        cursor.execute(
            "CREATE TRIGGER maintenance_storage_failure BEFORE UPDATE ON bursar.storage_settings "
            "FOR EACH ROW EXECUTE FUNCTION public.maintenance_storage_failure()"
        )
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.run_maintenance()")
        result = _fetch(cursor)[0]
        assert result["status"] == "partial"
        assert result["errors"] == [{"tenant_id": None, "step": "storage", "code": "P0001"}]
        cursor.execute("RESET ROLE")
        cursor.execute("SELECT last_maintenance_at, last_partition_maintenance_at FROM bursar.storage_settings")
        last_storage, last_partition = _fetch(cursor)
        assert last_storage is None
        assert last_partition is not None
        connection.rollback()


def test_partition_timestamp_failure_rolls_back_pass(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("""
            CREATE FUNCTION public.maintenance_schedule_failure() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.last_partition_maintenance_at IS DISTINCT FROM OLD.last_partition_maintenance_at THEN
                    RAISE EXCEPTION 'schedule failure' USING ERRCODE = 'P0001';
                END IF;
                RETURN NEW;
            END $$
        """)
        cursor.execute(
            "CREATE TRIGGER maintenance_schedule_failure BEFORE UPDATE ON bursar.storage_settings "
            "FOR EACH ROW EXECUTE FUNCTION public.maintenance_schedule_failure()"
        )
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SAVEPOINT maintenance_pass")
        with pytest.raises(psycopg2.Error) as error:
            cursor.execute("SELECT bursar.run_maintenance()")
        assert error.value.pgcode == "P0001"
        cursor.execute("ROLLBACK TO SAVEPOINT maintenance_pass")
        cursor.execute("RESET ROLE")
        cursor.execute("SELECT last_maintenance_at, last_partition_maintenance_at FROM bursar.storage_settings")
        last_storage, last_partition = _fetch(cursor)
        assert last_storage is None
        assert last_partition is None
        connection.rollback()


def test_partition_timeout_is_retried(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        schema, partition = _create_managed_partition(
            cursor, "bursar.usage_charge_payloads", datetime(2020, 1, 15, tzinfo=UTC)
        )
    with psycopg2.connect(pg_database_url) as blocker:
        with blocker.cursor() as cursor:
            cursor.execute(
                sql.SQL("LOCK TABLE {}.{} IN ACCESS SHARE MODE").format(
                    sql.Identifier(schema), sql.Identifier(partition)
                )
            )
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE bursar_operator")
            cursor.execute("SELECT bursar.run_maintenance()")
            result = _fetch(cursor)[0]
            assert result["status"] == "partial"
            assert result["has_more"]
            assert {"tenant_id": None, "step": "usage_charge_payloads", "code": "55P03"} in result["errors"]
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT last_partition_maintenance_at FROM bursar.storage_settings")
            assert _fetch(cursor)[0] is None
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.run_maintenance()")
        result = _fetch(cursor)[0]
        assert result["status"] == "completed"
        assert result["counts"]["partitions_dropped"] >= 1


@pytest.mark.parametrize("lock_name", ["bursar.storage.maintenance", "bursar.storage.partition.usage_charge_payloads"])
def test_busy_storage_or_partition_is_retried(pg_database_url: str, lock_name: str) -> None:
    with psycopg2.connect(pg_database_url) as blocker, blocker.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_name,))
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as maintenance:
            maintenance.execute("SET LOCAL ROLE bursar_operator")
            maintenance.execute("SELECT bursar.run_maintenance()")
            result = _fetch(maintenance)[0]
            assert result["status"] == "completed"
            assert result["has_more"]
            assert result["errors"] == []
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as check:
            check.execute("SELECT last_partition_maintenance_at FROM bursar.storage_settings")
            assert _fetch(check)[0] is None
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.run_maintenance()")
        assert _fetch(cursor)[0]["status"] == "completed"
        cursor.execute("RESET ROLE")
        cursor.execute("SELECT last_partition_maintenance_at FROM bursar.storage_settings")
        assert _fetch(cursor)[0] is not None


def test_cli_status_and_exit_codes(
    pg_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BURSAR_OPERATOR_DATABASE_URL", pg_database_url)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _create_managed_partition(cursor, "bursar.billing_event_payloads", datetime(2020, 1, 15, tzinfo=UTC))
        cursor.execute("UPDATE partman.part_config SET premake = 1 WHERE parent_table = 'bursar.usage_charge_payloads'")
    try:
        with pytest.raises(SystemExit) as exc:
            cli.main(["maintenance", "--limit", "5"])
        assert exc.value.code == 1
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "partial"
        assert result["errors"] == [{"tenant_id": None, "step": "usage_charge_payloads", "code": "55000"}]
        assert result["counts"]["partitions_dropped"] >= 1
    finally:
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                "UPDATE partman.part_config SET premake = 4 WHERE parent_table = 'bursar.usage_charge_payloads'"
            )
    cli.main(["maintenance"])
    assert json.loads(capsys.readouterr().out)["status"] == "completed"
    with psycopg2.connect(pg_database_url) as blocker, blocker.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('bursar.maintenance', 0))")
        cli.main(["maintenance"])
        assert json.loads(capsys.readouterr().out) == {"status": "busy"}
    with pytest.raises(SystemExit) as exc:
        cli.main(["maintenance", "--limit", "0"])
    assert exc.value.code == 1

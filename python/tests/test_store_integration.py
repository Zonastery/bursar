"""PostgreSQL integration coverage for the public v1 Bursar configuration."""

import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from bursar import Bursar, IdempotencyConflictError
from bursar.credits.postgres.store import PostgresStore, run_migrations
from bursar.credits.service import CreditsService
from bursar.credits.service_types import ReserveOptions, RunBilledOptions, SettleOptions
from bursar.credits.store import CreateLeaseOptions, SettleLeaseOptions, StoreError
from bursar.credits.types import CreditMetadata, DeductionResult, ExecuteGrantProgramRequest, LeaseResult
from bursar.errors import LeaseExpiredError
from bursar.metrics import UsageMetrics
from tests.conftest import TEST_TENANT_ID

pytestmark = [pytest.mark.integration]
USER_ID = "00000000-0000-0000-0000-000000000901"
REPLAY_USER_ID = "00000000-0000-0000-0000-000000000911"
TEAM_REPLAY_OWNER_ID = "00000000-0000-0000-0000-000000000921"
TEAM_CONCURRENT_OWNER_ID = "00000000-0000-0000-0000-000000000922"
TEAM_CHANGED_OWNER_ID = "00000000-0000-0000-0000-000000000923"

CONFIG = {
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
            }
        },
        "rate_cards": {
            "standard": {
                "operations": {
                    "completion": {
                        "rules": [
                            {
                                "when": {
                                    "model": {
                                        "op": "prefix",
                                        "value": "premium-",
                                    }
                                },
                                "charge": {
                                    "type": "expression",
                                    "formula": "input_tokens * 2 + output_tokens * 3",
                                },
                            }
                        ],
                        "unmatched": {
                            "action": "charge",
                            "charge": {
                                "type": "expression",
                                "formula": "input_tokens + output_tokens",
                            },
                        },
                    }
                }
            }
        },
    },
    "credits": {
        "buckets": {
            "grant": {
                "priority": 10,
                "expiry": {
                    "type": "after_grant",
                    "interval": {"unit": "day", "count": 7},
                    "timezone": "UTC",
                },
            },
            "purchased": {"priority": 20, "expiry": {"type": "never"}},
        },
        "default_bucket": "purchased",
    },
    "plans": {"pro": {"display_name": "Pro", "rank": 0, "rate_card": "standard"}},
}

CONCURRENCY_CONFIG = {
    "version": 1,
    "catalog": {"default_plan": "max_two"},
    "pricing": deepcopy(CONFIG["pricing"]),
    "credits": deepcopy(CONFIG["credits"]),
    "admission": {
        "policies": {
            "max_two": {"max_in_flight": 2},
            "headroom": {"max_in_flight": 10},
        }
    },
    "plans": {
        "max_two": {
            "display_name": "Max two",
            "rank": 0,
            "rate_card": "standard",
            "allowed_operations": ["completion"],
            "admission_policy": "max_two",
        },
        "headroom": {
            "display_name": "Headroom",
            "rank": 1,
            "rate_card": "standard",
            "allowed_operations": ["completion"],
            "admission_policy": "headroom",
        },
    },
}


@pytest.fixture
def store(pg_database_url: str) -> Iterator[PostgresStore]:
    owned_store = PostgresStore(
        pg_database_url,
        tenant_id=TEST_TENANT_ID,
        provider_environment="test",
    )
    try:
        yield owned_store
    finally:
        owned_store.close()


def _run_with_concurrent_stores[T](
    pg_database_url: str,
    worker_count: int,
    operation: Callable[[PostgresStore, int], T],
) -> list[T]:
    """Start one independently pooled store per worker at the same barrier."""
    start = Barrier(worker_count)

    def invoke(worker_index: int) -> T:
        with PostgresStore(
            pg_database_url,
            tenant_id=TEST_TENANT_ID,
            provider_environment="test",
            max_pool_size=1,
        ) as worker_store:
            start.wait(timeout=10)
            return operation(worker_store, worker_index)

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = [executor.submit(invoke, worker_index) for worker_index in range(worker_count)]
        return [future.result() for future in futures]


def _financial_snapshot(
    pg_database_url: str,
    user_id: str,
) -> tuple[Decimal, Decimal, int, int, int]:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                account.balance,
                COALESCE((
                    SELECT sum(entry.amount)
                    FROM bursar.credit_ledger_entries AS entry
                    WHERE entry.account_id = account.id
                ), 0),
                (
                    SELECT count(*)
                    FROM bursar.credit_ledger_entries AS entry
                    WHERE entry.account_id = account.id
                      AND entry.kind = 'usage'
                ),
                (
                    SELECT count(*)
                    FROM bursar.credit_usage_charges AS charge
                    WHERE charge.account_id = account.id
                ),
                (
                    SELECT count(DISTINCT charge.idempotency_key)
                    FROM bursar.credit_usage_charges AS charge
                    WHERE charge.account_id = account.id
                )
            FROM bursar.credit_accounts AS account
            WHERE account.tenant_id = %s
              AND account.subject_id = %s
              AND account.account_kind = 'personal'
            """,
            [TEST_TENANT_ID, user_id],
        )
        row = cursor.fetchone()
    assert row is not None
    balance, ledger_total, usage_entries, usage_charges, usage_keys = row
    return balance, ledger_total, usage_entries, usage_charges, usage_keys


def _active_lease_snapshot(
    pg_database_url: str,
    user_id: str,
) -> tuple[Decimal, int, Decimal]:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                account.balance,
                count(lease.id) FILTER (
                    WHERE lease.status = 'active' AND lease.expires_at > now()
                ),
                COALESCE(sum(lease.reserved_amount) FILTER (
                    WHERE lease.status = 'active' AND lease.expires_at > now()
                ), 0)
            FROM bursar.credit_accounts AS account
            LEFT JOIN bursar.credit_leases AS lease
              ON lease.account_id = account.id
            WHERE account.tenant_id = %s
              AND account.subject_id = %s
              AND account.account_kind = 'personal'
            GROUP BY account.id, account.balance
            """,
            [TEST_TENANT_ID, user_id],
        )
        row = cursor.fetchone()
    assert row is not None
    balance, active_count, reserved_total = row
    return balance, active_count, reserved_total


def _team_creation_snapshot(
    pg_database_url: str,
    idempotency_key: str,
) -> dict[str, object]:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                team.id::text AS team_id,
                team.name,
                account.id::text AS account_id,
                account.balance,
                (
                    SELECT count(*)::int
                    FROM bursar.credit_teams AS matching_team
                    WHERE matching_team.tenant_id = %s
                      AND matching_team.creation_idempotency_key = %s
                ) AS team_count,
                (
                    SELECT count(*)::int
                    FROM bursar.credit_team_members AS member
                    WHERE member.team_id = team.id
                ) AS member_count,
                (
                    SELECT count(*)::int
                    FROM bursar.credit_ledger_entries AS entry
                    WHERE entry.account_id = account.id
                      AND entry.kind = 'grant'
                      AND entry.operation = 'team_initial_grant'
                ) AS initial_grant_count,
                (
                    SELECT count(*)::int
                    FROM bursar.subjects AS subject
                    WHERE subject.tenant_id = %s
                ) AS tenant_subject_count,
                (
                    SELECT count(*)::int
                    FROM bursar.credit_teams AS tenant_team
                    WHERE tenant_team.tenant_id = %s
                ) AS tenant_team_count,
                (
                    SELECT count(*)::int
                    FROM bursar.credit_team_members AS tenant_member
                    WHERE tenant_member.tenant_id = %s
                ) AS tenant_member_count,
                (
                    SELECT count(*)::int
                    FROM bursar.credit_accounts AS tenant_account
                    WHERE tenant_account.tenant_id = %s
                ) AS tenant_account_count,
                (
                    SELECT count(*)::int
                    FROM bursar.credit_ledger_entries AS tenant_entry
                    WHERE tenant_entry.tenant_id = %s
                ) AS tenant_ledger_count
            FROM bursar.credit_teams AS team
            JOIN bursar.credit_accounts AS account
              ON account.subject_id = team.subject_id
             AND account.account_kind = 'team'
            WHERE team.tenant_id = %s
              AND team.creation_idempotency_key = %s
            """,
            [
                TEST_TENANT_ID,
                idempotency_key,
                TEST_TENANT_ID,
                TEST_TENANT_ID,
                TEST_TENANT_ID,
                TEST_TENANT_ID,
                TEST_TENANT_ID,
                TEST_TENANT_ID,
                idempotency_key,
            ],
        )
        row = cursor.fetchone()
        assert row is not None
        assert cursor.description is not None
        return dict(zip((column.name for column in cursor.description), row, strict=True))


def test_catalog_shape_validator_rejects_removed_nested_fields(
    pg_database_url: str,
) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            WITH schema AS (
                SELECT bursar.catalog_document_shape_schema() AS document
            )
            SELECT extensions.jsonb_matches_schema(
                schema.document::json,
                '{"version":1,"credits":{},"catalog":{"activation":{"mode":"on_publish"}}}'::jsonb
            )
            FROM schema
            """
        )
        assert cursor.fetchone()[0] is False  # type: ignore[reportOptionalSubscript]

        cursor.execute(
            """
            WITH schema AS (
                SELECT bursar.catalog_document_shape_schema() AS document
            )
            SELECT extensions.jsonb_matches_schema(
                jsonb_build_object(
                    '$defs', schema.document->'$defs',
                    '$ref', '#/$defs/AutoRechargeLimits'
                )::json,
                '{"max_purchases":1,"window":{"type":"calendar","unit":"month","count":1,"timezone":"UTC"},"max_charge_minor":100,"cooldown":{"unit":"hour","count":1},"max_failures":3}'::jsonb
            )
            FROM schema
            """
        )
        assert cursor.fetchone()[0] is False  # type: ignore[reportOptionalSubscript]


def test_migrations_are_idempotent_and_detect_checksum_mismatch(
    pg_database_url: str,
) -> None:
    run_migrations(pg_database_url)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT version, checksum FROM bursar.schema_migrations ORDER BY version LIMIT 1")
        version, checksum = cursor.fetchone()  # type: ignore[reportGeneralTypeIssues]
        cursor.execute(
            "UPDATE bursar.schema_migrations SET checksum = repeat('0', 64) WHERE version = %s",
            [version],
        )

    try:
        with pytest.raises(StoreError, match="checksum mismatch"):
            run_migrations(pg_database_url)
    finally:
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                "UPDATE bursar.schema_migrations SET checksum = %s WHERE version = %s",
                [checksum, version],
            )

    run_migrations(pg_database_url)

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO bursar.schema_migrations(version, checksum) VALUES (%s, %s)",
            ["999_obsolete.sql", "0" * 64],
        )
    try:
        with pytest.raises(StoreError, match="absent from this release"):
            run_migrations(pg_database_url)
    finally:
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM bursar.schema_migrations WHERE version = %s",
                ["999_obsolete.sql"],
            )


def test_migrations_reject_a_gap_before_replaying_sql(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM bursar.schema_migrations WHERE left(version, 3) = '002' "
            "RETURNING version, checksum, applied_at"
        )
        missing = cursor.fetchone()
        assert missing is not None
    try:
        with pytest.raises(StoreError, match="contiguous prefix"):
            run_migrations(pg_database_url)
    finally:
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute("INSERT INTO bursar.schema_migrations VALUES (%s, %s, %s)", missing)


@pytest.mark.concurrency
def test_migration_lock_timeout_fails_promptly_and_recovers(pg_database_url: str) -> None:
    holder = psycopg2.connect(pg_database_url)
    try:
        with holder.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ["bursar:migrations"],
            )

        started_at = time.monotonic()
        with pytest.raises(StoreError, match="lock timeout"):
            run_migrations(pg_database_url, lock_timeout_ms=100)
        assert time.monotonic() - started_at < 5
    finally:
        holder.rollback()
        holder.close()

    run_migrations(pg_database_url, lock_timeout_ms=1_000)


@pytest.mark.concurrency
def test_concurrent_migrations_serialize_pristine_database(pg_database_url: str) -> None:
    database_name = f"bursar_migration_race_{uuid4().hex}"
    admin_dsn = make_dsn(pg_database_url, dbname="postgres")
    pristine_dsn = make_dsn(pg_database_url, dbname=database_name)

    admin = psycopg2.connect(admin_dsn)
    try:
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
    finally:
        admin.close()

    try:
        start = Barrier(2)

        def migrate() -> None:
            start.wait()
            run_migrations(pristine_dsn)

        with ThreadPoolExecutor(max_workers=2) as executor:
            migrations = [executor.submit(migrate) for _ in range(2)]
            for migration in migrations:
                migration.result()

        with psycopg2.connect(pristine_dsn) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM bursar.schema_migrations")
            assert cursor.fetchone()[0] > 0  # type: ignore[reportOptionalSubscript]
    finally:
        admin = psycopg2.connect(admin_dsn)
        try:
            admin.autocommit = True
            with admin.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    [database_name],
                )
                cursor.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database_name)))
        finally:
            admin.close()


def test_invalid_charge_receipt_rolls_back_mutation(store: PostgresStore, monkeypatch: pytest.MonkeyPatch) -> None:
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(deepcopy(CONFIG))
    service.add_credits(USER_ID, Decimal("5"), idempotency_key="rollback-funding")
    repository = store._deduction_repo
    callproc = repository._callproc

    def invalidate_receipt(name: str, params: list[object]) -> list[object]:
        rows = callproc(name, params)
        if name == "post_usage":
            assert rows and rows[0]["balance_after"] == Decimal("3")
            rows[0]["balance_after"] = None
        return rows

    monkeypatch.setattr(repository, "_callproc", invalidate_receipt)
    with pytest.raises(StoreError):
        store.deduct_with_allowance(USER_ID, Decimal("2"), idempotency_key="rollback-charge")
    assert store.get_balance(USER_ID).balance == Decimal("5")
    assert store.get_operation_receipt(USER_ID, "rollback-charge", "charge") is None


def test_quota_denial_commits_notification(store: PostgresStore) -> None:
    config = deepcopy(CONFIG)
    config["plans"]["pro"]["allowed_operations"] = ["completion"]
    config["plans"]["pro"]["quotas"] = {
        "tokens": {
            "operation": "completion",
            "measure": "input_tokens",
            "limit": "1",
            "window": {"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"},
            "enforcement": "block",
        }
    }
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)
    service.set_user_plan(USER_ID, "pro")
    service.add_credits(USER_ID, Decimal("5"), idempotency_key="quota-funding")
    result = store.deduct_with_allowance(
        USER_ID, Decimal("1"), operation="completion", measures={"input_tokens": 2}, idempotency_key="quota-denied"
    )
    assert result.error == "quota_exceeded"
    assert any(event.event_type == "blocked" for event in store.list_quota_events(USER_ID))
    assert store.get_balance(USER_ID).balance == Decimal("5")


def test_lease_reserves_the_assignment_quota_window_used_by_direct_charges(store: PostgresStore) -> None:
    config = deepcopy(CONFIG)
    config["plans"]["pro"]["allowed_operations"] = ["completion"]
    config["plans"]["pro"]["quotas"] = {
        "tokens": {
            "operation": "completion",
            "measure": "input_tokens",
            "limit": "2",
            "window": {"type": "plan_assignment", "interval": {"unit": "month", "count": 1}, "timezone": "UTC"},
            "enforcement": "block",
        }
    }
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)
    store.set_user_plan(USER_ID, "pro", datetime.now(UTC) - timedelta(days=1))
    service.add_credits(USER_ID, Decimal("5"), idempotency_key="quota-fund")
    lease = store.create_lease(
        USER_ID,
        Decimal("1"),
        "completion",
        CreateLeaseOptions(idempotency_key="quota-hold", measures={"input_tokens": 2}),
    )
    assert lease.lease_id is not None
    assert (lease.available, lease.reserved_total) == (4, 1)
    assert store.get_quota_state(USER_ID)[0].reserved == 2
    blocked = store.deduct_with_allowance(
        USER_ID, Decimal("1"), operation="completion", measures={"input_tokens": 1}, idempotency_key="quota-charge"
    )
    assert blocked.error == "quota_exceeded"

    service.add_credits(USER_ID, Decimal("2"), idempotency_key="quota-more")
    renewed = store.renew_lease(USER_ID, lease.lease_id, 600)
    assert (renewed.available, renewed.reserved_total) == (6, 1)
    assert renewed.minimum_balance == lease.minimum_balance
    options = SettleLeaseOptions(idempotency_key="quota-settle", measures={"input_tokens": 1})
    settled = store.settle_lease(USER_ID, lease.lease_id, Decimal("1"), options)
    assert settled.balance_after == 6
    assert settled.bucket_breakdown == {"purchased": Decimal("1")}
    quota = store.get_quota_state(USER_ID)[0]
    assert (quota.reserved, quota.consumed) == (0, 1)

    # The second write changes the balance. A replay still describes the first debit.
    charged = store.deduct_with_allowance(
        USER_ID, Decimal("1"), operation="completion", measures={"input_tokens": 1}, idempotency_key="quota-next"
    )
    assert charged.balance_after == 5
    replay = store.settle_lease(USER_ID, lease.lease_id, Decimal("1"), options)
    assert replay.idempotent and replay.balance_after == 6
    assert replay.bucket_breakdown == settled.bucket_breakdown
    assert store.get_quota_state(USER_ID)[0].consumed == 2


def test_direct_charge_reclaims_expired_fixed_quota_and_allowance(store: PostgresStore) -> None:
    config = deepcopy(CONFIG)
    plan = config["plans"]["pro"]
    plan["allowed_operations"] = ["completion"]
    plan["credit_allowance"] = {
        "amount": "2",
        "priority": 5,
        "window": {"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"},
    }
    plan["quotas"] = {
        "tokens": {
            "operation": "completion",
            "measure": "input_tokens",
            "limit": "2",
            "window": {"type": "plan_assignment", "interval": {"unit": "month", "count": 1}, "timezone": "UTC"},
            "enforcement": "block",
        }
    }
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)
    store.set_user_plan(USER_ID, "pro", datetime.now(UTC) - timedelta(days=1))
    lease = store.create_lease(
        USER_ID, Decimal("2"), "completion", CreateLeaseOptions(idempotency_key="hold", measures={"input_tokens": 2})
    )
    assert lease.lease_id is not None
    assert store.get_quota_state(USER_ID)[0].reserved == 2
    _expire_lease(store, lease.lease_id)
    assert store.get_quota_state(USER_ID)[0].reserved == 0
    allowance = service.check_allowance(USER_ID)
    assert allowance is not None and allowance.allowance_remaining == 2

    charge = store.deduct_with_allowance(
        USER_ID, Decimal("2"), operation="completion", measures={"input_tokens": 2}, idempotency_key="direct"
    )
    assert charge.error is None
    assert charge.allowance_consumed == 2 and charge.amount == 0
    quota = store.get_quota_state(USER_ID)[0]
    assert (quota.reserved, quota.consumed) == (0, 2)
    assert store.expire_leases(25) == 0


def test_rolling_windows_count_earlier_charges_in_the_same_transaction(store: PostgresStore) -> None:
    config = deepcopy(CONFIG)
    window = {"type": "rolling", "duration": {"unit": "day", "count": 1}}
    plan = config["plans"]["pro"]
    plan["allowed_operations"] = ["completion"]
    plan["credit_allowance"] = {"amount": "2", "priority": 5, "window": window}
    plan["quotas"] = {
        "tokens": {
            "operation": "completion",
            "measure": "input_tokens",
            "limit": "2",
            "window": window,
            "enforcement": "block",
        }
    }
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)
    store.set_user_plan(USER_ID, "pro")
    service.add_credits(USER_ID, Decimal("5"), idempotency_key="rolling-fund")
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cursor.execute("SET LOCAL bursar.provider_environment TO 'test'")
        cursor.execute(
            """
            SELECT lease_id FROM bursar.create_lease_for_operation(
                %s, 'completion', 1, 'same-transaction', p_measures => '{"input_tokens":1}'
            )
            """,
            (USER_ID,),
        )
        lease = cursor.fetchone()
        assert lease is not None and lease[0] is not None
        cursor.execute("SELECT status FROM bursar.change_lease(%s, %s, 'release')", (USER_ID, lease[0]))
        assert cursor.fetchone() == ("released",)

        for key, expected in (("first", (2, 0, None)), ("second", (0, 2, None)), ("third", (0, 0, "quota_exceeded"))):
            cursor.execute(
                """
                SELECT allowance_covered, charged, error_code
                FROM bursar.post_usage(
                    %s, 'completion', 2, %s, 'billable', p_measures => '{"input_tokens":1}'
                )
                """,
                (USER_ID, key),
            )
            assert cursor.fetchone() == expected
            cursor.execute("SELECT allowance_remaining FROM bursar.get_subject_allowance(%s)", (USER_ID,))
            assert cursor.fetchone() == (0,)

        cursor.execute(
            """
            SELECT error_code FROM bursar.create_lease_for_operation(
                %s, 'completion', 1, 'after-charges', p_measures => '{"input_tokens":1}'
            )
            """,
            (USER_ID,),
        )
        assert cursor.fetchone() == ("quota_exceeded",)


@pytest.mark.concurrency
def test_concurrent_unique_deductions_prevent_double_spend(
    pg_database_url: str,
    store: PostgresStore,
) -> None:
    user_id = "00000000-0000-0000-0000-000000000921"
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(deepcopy(CONCURRENCY_CONFIG))
    service.add_credits(
        user_id,
        Decimal("5"),
        entry_type="purchase",
        idempotency_key="concurrent-double-spend-funding",
    )

    def charge(worker_store: PostgresStore, worker_index: int) -> DeductionResult:
        return worker_store.deduct_with_allowance(
            user_id,
            Decimal("1"),
            operation="completion",
            idempotency_key=f"concurrent-double-spend:{worker_index}",
        )

    results = _run_with_concurrent_stores(pg_database_url, 12, charge)
    successes = [result for result in results if result.error is None]
    failures = [result for result in results if result.error is not None]

    assert len(successes) == 5
    assert len(failures) == 7
    assert {result.error for result in failures} == {"insufficient_credits"}
    assert len({result.entry_id for result in successes}) == 5
    assert {result.balance_after for result in successes} == {
        Decimal("0"),
        Decimal("1"),
        Decimal("2"),
        Decimal("3"),
        Decimal("4"),
    }

    balance, ledger_total, usage_entries, usage_charges, usage_keys = _financial_snapshot(
        pg_database_url,
        user_id,
    )
    assert balance == Decimal("0")
    assert ledger_total == balance
    assert usage_entries == 5
    assert usage_charges == 5
    assert usage_keys == 5


@pytest.mark.concurrency
def test_concurrent_same_key_deduction_replays_one_logical_debit(
    pg_database_url: str,
    store: PostgresStore,
) -> None:
    user_id = "00000000-0000-0000-0000-000000000922"
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(deepcopy(CONCURRENCY_CONFIG))
    service.add_credits(
        user_id,
        Decimal("10"),
        entry_type="purchase",
        idempotency_key="concurrent-replay-funding",
    )

    def replay(worker_store: PostgresStore, _worker_index: int) -> DeductionResult:
        return worker_store.deduct_with_allowance(
            user_id,
            Decimal("2"),
            operation="completion",
            idempotency_key="concurrent-replay-one-debit",
        )

    results = _run_with_concurrent_stores(pg_database_url, 12, replay)

    assert all(result.error is None for result in results)
    assert len({result.entry_id for result in results}) == 1
    assert len({result.usage_charge_id for result in results}) == 1
    assert sum(not result.idempotent for result in results) == 1
    assert sum(result.idempotent for result in results) == 11
    assert {result.balance_after for result in results} == {Decimal("8")}

    balance, ledger_total, usage_entries, usage_charges, usage_keys = _financial_snapshot(
        pg_database_url,
        user_id,
    )
    assert balance == Decimal("8")
    assert ledger_total == balance
    assert usage_entries == 1
    assert usage_charges == 1
    assert usage_keys == 1


@pytest.mark.concurrency
def test_concurrent_lease_admission_enforces_max_concurrent_and_headroom(
    pg_database_url: str,
    store: PostgresStore,
) -> None:
    max_concurrent_user = "00000000-0000-0000-0000-000000000923"
    headroom_user = "00000000-0000-0000-0000-000000000924"
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(deepcopy(CONCURRENCY_CONFIG))
    service.add_credits(
        max_concurrent_user,
        Decimal("100"),
        entry_type="purchase",
        idempotency_key="concurrent-lease-limit-funding",
    )
    service.add_credits(
        headroom_user,
        Decimal("5"),
        entry_type="purchase",
        idempotency_key="concurrent-lease-headroom-funding",
    )
    service.set_user_plan(headroom_user, "headroom")

    def acquire_with_limit(worker_store: PostgresStore, worker_index: int) -> LeaseResult:
        return worker_store.create_lease(
            max_concurrent_user,
            Decimal("1"),
            "completion",
            CreateLeaseOptions(
                idempotency_key=f"concurrent-lease-limit:{worker_index}",
                floor=Decimal("0"),
                max_concurrent=2,
                ttl_seconds=60,
            ),
        )

    limited_results = _run_with_concurrent_stores(pg_database_url, 12, acquire_with_limit)
    limited_successes = [result for result in limited_results if result.error is None]
    limited_failures = [result for result in limited_results if result.error is not None]
    assert len(limited_successes) == 2
    assert len({result.lease_id for result in limited_successes}) == 2
    assert len(limited_failures) == 10
    assert {result.error for result in limited_failures} == {"max_concurrent_reached"}

    def acquire_against_headroom(worker_store: PostgresStore, worker_index: int) -> LeaseResult:
        return worker_store.create_lease(
            headroom_user,
            Decimal("2"),
            "completion",
            CreateLeaseOptions(
                idempotency_key=f"concurrent-lease-headroom:{worker_index}",
                floor=Decimal("0"),
                max_concurrent=10,
                ttl_seconds=60,
            ),
        )

    headroom_results = _run_with_concurrent_stores(pg_database_url, 12, acquire_against_headroom)
    headroom_successes = [result for result in headroom_results if result.error is None]
    headroom_failures = [result for result in headroom_results if result.error is not None]
    assert len(headroom_successes) == 2
    assert len({result.lease_id for result in headroom_successes}) == 2
    assert len(headroom_failures) == 10
    assert {result.error for result in headroom_failures} == {"insufficient_headroom"}

    assert _active_lease_snapshot(pg_database_url, max_concurrent_user) == (
        Decimal("100"),
        2,
        Decimal("2"),
    )
    assert _active_lease_snapshot(pg_database_url, headroom_user) == (
        Decimal("5"),
        2,
        Decimal("4"),
    )
    limited_availability = store.get_available(max_concurrent_user)
    headroom_availability = store.get_available(headroom_user)
    assert (limited_availability.available, limited_availability.reserved) == (
        Decimal("98"),
        Decimal("2"),
    )
    assert (headroom_availability.available, headroom_availability.reserved) == (
        Decimal("1"),
        Decimal("4"),
    )


def test_run_billed_releases_failed_work_and_can_charge_afterward(store: PostgresStore) -> None:
    user_id = "00000000-0000-0000-0000-000000000926"
    bursar = Bursar(credit_store=store)
    bursar.catalog.publish_and_activate(deepcopy(CONFIG))
    service = bursar.credits
    service.add_credits(user_id, Decimal("10"), entry_type="purchase", idempotency_key="billed-funding")

    def fail_work() -> tuple[str, Decimal]:
        available = service.get_available(user_id)
        assert available.reserved == Decimal("7")
        assert available.available == Decimal("3")
        raise RuntimeError("provider timeout")

    with pytest.raises(RuntimeError, match="provider timeout"):
        service.run_billed(
            user_id,
            RunBilledOptions(estimate=Decimal("7"), do_work=fail_work, operation_key="billed-failure"),
        )

    available = service.get_available(user_id)
    assert available.balance == Decimal("10")
    assert available.reserved == Decimal("0")
    assert available.available == Decimal("10")

    result = service.run_billed(
        user_id,
        RunBilledOptions(
            estimate=Decimal("7"),
            do_work=lambda: ("completed", Decimal("2.123456")),
            operation_key="billed-success",
        ),
    )
    assert result.result == "completed"
    assert result.deduction.amount == Decimal("2.123456")
    available = service.get_available(user_id)
    assert available.reserved == Decimal("0")
    assert available.available == Decimal("7.876544")
    balance, ledger_total, usage_entries, usage_charges, usage_keys = _financial_snapshot(store.database_url, user_id)
    assert balance == ledger_total == Decimal("7.876544")
    assert (usage_entries, usage_charges, usage_keys) == (1, 1, 1)


def test_lease_settlement_replay_and_changed_payload_have_no_extra_accounting(
    store: PostgresStore,
) -> None:
    user_id = "00000000-0000-0000-0000-000000000925"
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(deepcopy(CONFIG))
    service.add_credits(
        user_id,
        Decimal("10"),
        entry_type="purchase",
        idempotency_key="settlement-replay-funding",
    )

    lease = service.reserve(
        user_id,
        Decimal("3"),
        ReserveOptions(idempotency_key="settlement-replay-reserve", ttl=60),
    )
    assert lease.lease_id is not None
    first = service.settle(
        user_id,
        lease.lease_id,
        Decimal("2"),
        SettleOptions(idempotency_key="settlement-replay-settle"),
    )
    replay = service.settle(
        user_id,
        lease.lease_id,
        Decimal("2"),
        SettleOptions(idempotency_key="settlement-replay-settle"),
    )

    assert first.error is None
    assert first.idempotent is False
    assert first.amount == Decimal("2")
    assert first.balance_after == Decimal("8")
    assert replay.entry_id == first.entry_id
    assert replay.usage_charge_id == first.usage_charge_id
    assert replay.idempotent is True
    assert replay.amount == Decimal("2")
    assert replay.balance_after == Decimal("8")

    receipt = service.get_operation_receipt(user_id, "settlement-replay-reserve", "lease")
    assert receipt is not None
    assert receipt.receipt_id == lease.lease_id
    assert receipt.status == "settled"
    assert receipt.charged == Decimal("2")
    assert receipt.usage_charge_id == first.usage_charge_id
    assert service.get_operation_receipt(USER_ID, "settlement-replay-reserve", "lease") is None

    with pytest.raises(StoreError, match="settlement_conflict"):
        service.settle(
            user_id,
            lease.lease_id,
            Decimal("2.5"),
            SettleOptions(idempotency_key="settlement-replay-settle"),
        )

    balance, ledger_total, usage_entries, usage_charges, usage_keys = _financial_snapshot(
        store.database_url,
        user_id,
    )
    assert balance == Decimal("8")
    assert ledger_total == Decimal("8")
    assert usage_entries == 1
    assert usage_charges == 1
    assert usage_keys == 1

    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT lease.status, lease.reserved_amount, charge.requested
            FROM bursar.credit_leases AS lease
            JOIN bursar.credit_usage_charges AS charge ON charge.id = lease.usage_charge_id
            WHERE lease.id = %s
            """,
            [lease.lease_id],
        )
        assert cursor.fetchone() == ("settled", Decimal("3.000000"), Decimal("2.000000"))


def test_raw_settlement_replays_only_an_identical_receipt(store: PostgresStore) -> None:
    user_id = str(uuid4())
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(deepcopy(CONFIG))
    service.add_credits(user_id, Decimal("5"), entry_type="purchase", idempotency_key="raw-funding")
    lease = service.reserve(user_id, Decimal("3"), ReserveOptions(idempotency_key="raw-reserve"))
    assert lease.lease_id is not None
    original = service.settle(user_id, lease.lease_id, Decimal("2"), SettleOptions(idempotency_key="final"))
    assert original.error is None
    replay = service.settle(user_id, lease.lease_id, Decimal("2"), SettleOptions(idempotency_key="final"))
    assert replay.idempotent and replay.entry_id == original.entry_id
    with pytest.raises(StoreError, match="settlement_conflict"):
        service.settle(
            user_id,
            lease.lease_id,
            Decimal("2"),
            SettleOptions(idempotency_key="final", metadata=CreditMetadata.model_validate({"note": "changed"})),
        )
    with pytest.raises(StoreError, match="settlement_conflict"):
        service.settle(user_id, lease.lease_id, Decimal("2"), SettleOptions(idempotency_key="other"))
    assert _financial_snapshot(store.database_url, user_id)[:2] == (Decimal("3"), Decimal("3"))


def test_lease_release_is_idempotent_and_prevents_renewal(store: PostgresStore) -> None:
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(deepcopy(CONFIG))
    service.add_credits(USER_ID, Decimal("5"), idempotency_key="release-funding")
    lease = service.reserve(USER_ID, Decimal("3"), ReserveOptions(idempotency_key="release-hold"))
    assert lease.lease_id is not None
    other_user = str(uuid4())
    assert store.release_lease(other_user, lease.lease_id).reason == "missing_lease"
    assert store.get_available(USER_ID).reserved == 3
    assert store.release_lease(USER_ID, lease.lease_id).released
    assert store.release_lease(USER_ID, lease.lease_id).released
    assert store.renew_lease(USER_ID, lease.lease_id, 60).error == "released_lease"
    assert store.get_available(USER_ID).reserved == 0


def _expire_lease(store: PostgresStore, lease_id: str) -> None:
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.mutation_context', 'internal', true)")
        cursor.execute(
            """
            UPDATE bursar.credit_leases
            SET created_at = created_at - interval '2 minutes',
                expires_at = now() - interval '1 second'
            WHERE id = %s
            """,
            [lease_id],
        )
        assert cursor.rowcount == 1


def test_expired_lease_releases_reservation_and_cannot_settle(
    store: PostgresStore,
) -> None:
    user_id = "00000000-0000-0000-0000-000000000926"
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(deepcopy(CONFIG))
    service.add_credits(user_id, Decimal("4"), idempotency_key="lease-expiry-funding")

    lease = service.reserve(
        user_id,
        Decimal("3"),
        ReserveOptions(idempotency_key="lease-expiry-reserve", ttl=60),
    )
    assert lease.lease_id is not None
    assert store.get_available(user_id).available == Decimal("1")
    assert store.get_available(user_id).reserved == Decimal("3")

    _expire_lease(store, lease.lease_id)
    assert store.expire_leases(25) == 1
    assert store.get_available(user_id).available == Decimal("4")
    assert store.get_available(user_id).reserved == Decimal("0")
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT status FROM bursar.credit_leases WHERE id = %s", [lease.lease_id])
        assert cursor.fetchone() == ("expired",)

    with pytest.raises(LeaseExpiredError):
        service.settle(
            user_id,
            lease.lease_id,
            Decimal("2"),
            SettleOptions(idempotency_key="lease-expiry-settle"),
        )

    balance, ledger_total, usage_entries, usage_charges, _usage_keys = _financial_snapshot(
        store.database_url,
        user_id,
    )
    assert balance == Decimal("4")
    assert ledger_total == Decimal("4")
    assert usage_entries == 0
    assert usage_charges == 0

    replacement = service.reserve(
        user_id,
        Decimal("3"),
        ReserveOptions(idempotency_key="lease-expiry-replacement", ttl=60),
    )
    assert replacement.amount == Decimal("3")
    assert replacement.lease_id is not None
    service.release(user_id, replacement.lease_id)


@pytest.mark.parametrize("change_to_prepaid", [False, True])
def test_lease_settles_actual_overdraft_above_estimate_within_admitted_credit_line(
    store: PostgresStore,
    change_to_prepaid: bool,
) -> None:
    user_id = "00000000-0000-0000-0000-000000000927"
    config = deepcopy(CONFIG)
    config["plans"]["pro"]["allowed_operations"] = ["completion"]
    config["credits"]["policies"] = {"line": {"type": "credit_line", "limit": "5"}}
    config["plans"]["pro"]["credit_policy"] = "line"
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)
    service.set_user_plan(user_id, "pro")

    lease = service.reserve(
        user_id,
        Decimal("2"),
        ReserveOptions(
            idempotency_key="overdraft-estimate-reserve",
            operation_type="completion",
            ttl=60,
        ),
    )
    assert lease.lease_id is not None
    assert lease.billing_mode == "overdraft"
    assert lease.minimum_balance == Decimal("-5")

    if change_to_prepaid:
        del config["plans"]["pro"]["credit_policy"]
        service.catalog.publish_and_activate(config)
        service.set_user_plan(user_id, "pro")
        with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
            cursor.execute("SET LOCAL bursar.provider_environment TO 'test'")
            cursor.execute(
                """
                SELECT error_code FROM bursar.post_credit(
                    %s, 'usage', -1, 'completion', 'outside-settlement',
                    jsonb_build_object('lease_id', %s::uuid), p_minimum_balance => -5
                )
                """,
                (user_id, lease.lease_id),
            )
            assert cursor.fetchone() == ("policy_mismatch",)

    settled = service.settle(
        user_id,
        lease.lease_id,
        Decimal("4"),
        SettleOptions(idempotency_key="overdraft-estimate-settle"),
    )
    assert settled.amount == Decimal("4")
    assert settled.balance_after == Decimal("-4")
    assert service.get_balance(user_id).balance == Decimal("-4")

    balance, ledger_total, usage_entries, usage_charges, usage_keys = _financial_snapshot(
        store.database_url,
        user_id,
    )
    assert balance == Decimal("-4")
    assert ledger_total == Decimal("-4")
    assert usage_entries == 1
    assert usage_charges == 1
    assert usage_keys == 1
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT lease.status, lease.reserved_amount, charge.requested
            FROM bursar.credit_leases AS lease
            JOIN bursar.credit_usage_charges AS charge ON charge.id = lease.usage_charge_id
            WHERE lease.id = %s
            """,
            [lease.lease_id],
        )
        assert cursor.fetchone() == ("settled", Decimal("2.000000"), Decimal("4.000000"))


def test_debt_is_reconstructible_from_ledger_and_lot_movements(store: PostgresStore) -> None:
    service = CreditsService(store=store)
    config = deepcopy(CONFIG)
    config["credits"]["policies"] = {"line": {"type": "credit_line", "limit": "5"}}
    config["plans"]["pro"].update({"allowed_operations": ["completion"], "credit_policy": "line"})
    service.catalog.publish_and_activate(config)
    service.set_user_plan(USER_ID, "pro")
    funding = service.add_credits(USER_ID, Decimal("2"), entry_type="purchase", idempotency_key="fund")
    charge = service.deduct(
        USER_ID,
        UsageMetrics(
            operation="completion", measures={"input_tokens": 5, "output_tokens": 0}, dimensions={"model": "standard"}
        ),
        idempotency_key="spend",
    )
    assert charge.entry_id is not None and charge.balance_after == Decimal("-3")

    # The original contribution is fully spent, so its clawback is all debt.
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute(
            "SELECT balance_after, error_code FROM bursar.clawback_credit_source(%s, 2, 'clawback')",
            (funding.entry_id,),
        )
        assert cursor.fetchone() == (Decimal("-5"), None)

    repayment = service.add_credits(USER_ID, Decimal("3"), entry_type="grant", idempotency_key="repay")
    assert repayment.new_balance == Decimal("-2")
    # The refund restores 2, repays 2 and creates a fresh lot of 1.
    refund = service.refund_credits(charge.entry_id, idempotency_key="refund")
    assert refund.new_balance == Decimal("3")

    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT e.kind, e.balance_after,
                CASE WHEN e.amount < 0 THEN
                    -e.amount - COALESCE((
                        SELECT sum(a.amount) FROM bursar.credit_lot_allocations a
                        WHERE a.tenant_id = e.tenant_id AND a.debit_entry_id = e.id
                    ), 0)
                ELSE
                    e.amount - COALESCE((
                        SELECT s.amount FROM bursar.credit_lot_sources s
                        WHERE s.tenant_id = e.tenant_id AND s.ledger_entry_id = e.id
                    ), 0) - COALESCE((
                        SELECT sum(r.amount) FROM bursar.credit_lot_restorations r
                        WHERE r.tenant_id = e.tenant_id AND r.refund_entry_id = e.id
                    ), 0)
                END AS debt_amount
            FROM bursar.credit_ledger_entries e
            JOIN bursar.credit_accounts c ON c.tenant_id = e.tenant_id AND c.id = e.account_id
            WHERE c.tenant_id = %s AND c.subject_id = %s
            ORDER BY e.created_at, e.id
            """,
            (TEST_TENANT_ID, USER_ID),
        )
        assert cursor.fetchall() == [
            ("purchase", 2, 0),
            ("usage", -3, 3),
            ("refund_clawback", -5, 2),
            ("grant", -2, 3),
            ("refund", 3, 2),
        ]


def test_refund_replays_original_balance_after_restored_credits_expire(store: PostgresStore) -> None:
    service = CreditsService(store=store)
    config = deepcopy(CONFIG)
    config["plans"]["pro"]["allowed_operations"] = ["completion"]
    service.catalog.publish_and_activate(config)
    service.set_user_plan(USER_ID, "pro")
    expiring = service.add_credits(USER_ID, Decimal("2"), bucket="grant", idempotency_key="expiring")
    service.add_credits(USER_ID, Decimal("3"), bucket="purchased", idempotency_key="permanent")
    debit = service.deduct(
        USER_ID,
        UsageMetrics(
            operation="completion", measures={"input_tokens": 5, "output_tokens": 0}, dimensions={"model": "standard"}
        ),
        idempotency_key="debit",
    )
    assert debit.entry_id is not None
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.mutation_context', 'internal', true)")
        cursor.execute(
            "UPDATE bursar.credit_lots SET expires_at = now() WHERE source_entry_id = %s",
            (expiring.entry_id,),
        )

    # A partial refund restores the last-spent purchased lot first. Only the
    # remaining refund crosses back into the earlier, now expired grant.
    partial = service.refund_credits(debit.entry_id, amount=Decimal("2"), idempotency_key="partial")
    assert partial.new_balance == Decimal("2")
    first = service.refund_credits(debit.entry_id, idempotency_key="refund")
    assert first.amount == Decimal("3")
    assert first.new_balance == Decimal("3")
    service.add_credits(USER_ID, Decimal("7"), idempotency_key="later")
    replay = service.refund_credits(debit.entry_id, idempotency_key="refund")
    assert replay.refund_entry_id == first.refund_entry_id
    assert replay.new_balance == first.new_balance
    assert service.get_balance(USER_ID).balance == Decimal("10")


def test_timestamped_credit_requests_replay_across_session_timezones(store: PostgresStore) -> None:
    CreditsService(store=store).catalog.publish_and_activate(CONFIG)
    expiry = datetime.now(UTC) + timedelta(days=7)
    event_at = datetime.now(UTC)
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cursor.execute("SET LOCAL bursar.provider_environment TO 'test'")
        for timezone, replayed in (("UTC", False), ("Asia/Kolkata", True)):
            cursor.execute("SELECT set_config('TimeZone', %s, true)", (timezone,))
            cursor.execute(
                """
                SELECT replayed, error_code FROM bursar.post_credit(
                    %s, 'grant', 2, 'grant', 'timed-grant', p_expires_at => %s
                )
                """,
                (USER_ID, expiry),
            )
            assert cursor.fetchone() == (replayed, None)
            cursor.execute(
                """
                SELECT replayed, error_code FROM bursar.charge_usage(
                    %s, 'completion', 1, 'timed-charge', p_event_at => %s
                )
                """,
                (USER_ID, event_at),
            )
            assert cursor.fetchone() == (replayed, None)
        cursor.execute(
            """
            SELECT error_code FROM bursar.charge_usage(%s, 'completion', 1, 'timed-charge', p_event_at => %s)
            """,
            (USER_ID, event_at + timedelta(microseconds=1)),
        )
        assert cursor.fetchone() == ("idempotency_conflict",)


def test_settlement_reports_net_debit_and_full_allowance_replay(store: PostgresStore) -> None:
    config = deepcopy(CONFIG)
    config["plans"]["pro"]["allowed_operations"] = ["completion"]
    config["plans"]["pro"]["credit_allowance"] = {
        "amount": "5",
        "priority": 5,
        "window": {"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"},
    }
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)
    service.set_user_plan(USER_ID, "pro")
    service.add_credits(USER_ID, Decimal("12"), idempotency_key="settlement-allowance-fund")
    lease = service.reserve(
        USER_ID,
        Decimal("4"),
        ReserveOptions(operation_type="completion", idempotency_key="settlement-allowance-reserve"),
    )
    assert lease.lease_id is not None
    assert (lease.available, lease.reserved_total) == (12, 0)
    options = SettleOptions(idempotency_key="settlement-allowance-settle")
    result = service.settle(USER_ID, lease.lease_id, Decimal("4"), options)
    service.add_credits(USER_ID, Decimal("3"), idempotency_key="settlement-allowance-more")
    replay = service.settle(USER_ID, lease.lease_id, Decimal("4"), options)
    assert result.amount == 0 and result.allowance_consumed == 4 and result.entry_id is None
    assert replay.idempotent and replay.amount == 0 and replay.balance_after == 12


def test_allowance_is_consumed_before_purchased_bucket_debit(
    store: PostgresStore,
) -> None:
    user_id = "00000000-0000-0000-0000-000000000928"
    config = deepcopy(CONFIG)
    config["plans"]["pro"]["allowed_operations"] = ["completion"]
    config["plans"]["pro"]["credit_allowance"] = {
        "amount": "5",
        "priority": 5,
        "window": {"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"},
    }
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)
    service.set_user_plan(user_id, "pro")
    service.add_credits(
        user_id,
        Decimal("3"),
        entry_type="purchase",
        bucket="purchased",
        idempotency_key="allowance-partial-funding",
    )

    usage = UsageMetrics(
        operation="completion",
        measures={"input_tokens": Decimal("0"), "output_tokens": Decimal("4")},
        dimensions={"model": "standard"},
    )
    allowance_only = service.deduct(user_id, usage, idempotency_key="allowance-only-charge")
    allowance_then_bucket = service.deduct(user_id, usage, idempotency_key="allowance-partial-charge")

    assert allowance_only.amount == Decimal("0")
    assert allowance_only.allowance_consumed == Decimal("4")
    assert allowance_then_bucket.amount == Decimal("3")
    assert allowance_then_bucket.allowance_consumed == Decimal("1")
    assert allowance_then_bucket.bucket_breakdown == {"purchased": Decimal("3")}
    allowance = service.check_allowance(user_id)
    assert allowance is not None
    assert allowance.allowance_remaining == Decimal("0")
    assert service.get_balance(user_id).balance == Decimal("0")

    balance, ledger_total, usage_entries, usage_charges, usage_keys = _financial_snapshot(
        store.database_url,
        user_id,
    )
    assert balance == Decimal("0")
    assert ledger_total == Decimal("0")
    assert usage_entries == 1
    assert usage_charges == 2
    assert usage_keys == 2


def test_fixed_allowance_charges_are_plan_scoped_and_replay_after_exhaustion(store: PostgresStore) -> None:
    config = deepcopy(CONFIG)
    config["plans"]["pro"]["allowed_operations"] = ["completion"]
    config["plans"]["pro"]["credit_allowance"] = {
        "amount": "5",
        "priority": 5,
        "window": {"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"},
    }
    config["plans"]["plus"] = {**config["plans"]["pro"], "display_name": "Plus", "rank": 1}
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)
    store.set_user_plan(USER_ID, "pro")
    service.add_credits(USER_ID, Decimal("3"), idempotency_key="fund")

    def charge(key: str, amount: int) -> DeductionResult:
        return store.deduct_with_allowance(USER_ID, Decimal(amount), operation="completion", idempotency_key=key)

    assert charge("pro", 2).allowance_consumed == 2
    store.set_user_plan(USER_ID, "plus")
    assert charge("plus", 1).allowance_consumed == 1
    store.set_user_plan(USER_ID, "pro")
    assert charge("pro-rest", 3).allowance_consumed == 3
    paid = charge("paid", 2)
    assert paid.amount == 2 and paid.allowance_consumed == 0
    free_replay = charge("pro", 2)
    assert free_replay.idempotent and free_replay.balance_after == 3
    assert charge("pro", 1).error == "idempotency_conflict"
    replay = charge("paid", 2)
    assert replay.idempotent and replay.usage_charge_id == paid.usage_charge_id
    assert charge("paid", 1).error == "idempotency_conflict"
    assert store.get_balance(USER_ID).balance == 1


def test_add_credits_idempotent_replay_uses_one_ledger_entry(store: PostgresStore) -> None:
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(CONFIG)
    first = service.add_credits(
        REPLAY_USER_ID,
        Decimal("25"),
        entry_type="purchase",
        idempotency_key="integration:add-replay",
    )
    replay = service.add_credits(
        REPLAY_USER_ID,
        Decimal("25"),
        entry_type="purchase",
        idempotency_key="integration:add-replay",
    )

    assert replay.entry_id == first.entry_id
    assert service.get_balance(REPLAY_USER_ID).balance == Decimal("25")


def test_public_config_round_trips_and_prices_generic_usage(store: PostgresStore) -> None:
    service = CreditsService(store=store)
    config = deepcopy(CONFIG)
    config["pricing"]["operations"]["free_export"] = {
        "measures": {"calls": {"unit": "call"}},
        "dimensions": {},
    }
    config["pricing"]["rate_cards"]["standard"]["operations"]["free_export"] = {
        "rules": [],
        "unmatched": {"action": "charge", "charge": {"type": "flat", "amount": "0"}},
    }
    service.catalog.publish_and_activate(config)
    service.add_credits(
        USER_ID,
        Decimal("100"),
        entry_type="purchase",
        bucket="purchased",
        idempotency_key="new-schema-grant-1",
    )

    deduction = service.deduct(
        USER_ID,
        UsageMetrics(
            operation="completion",
            measures={"input_tokens": Decimal("2"), "output_tokens": Decimal("4")},
            dimensions={"model": "premium-x"},
        ),
        idempotency_key="new-schema-charge-1",
    )

    assert deduction.amount == Decimal("16")
    free = service.deduct(
        USER_ID,
        UsageMetrics(operation="free_export", measures={"calls": Decimal("1")}, dimensions={}),
        idempotency_key="new-schema-free-usage",
    )
    assert free.amount == Decimal("0")
    usage = service.list_usage_charges(USER_ID, limit=200)
    free_charge = next(item for item in usage.items if item.idempotency_key == "new-schema-free-usage")
    assert free_charge.operation == "free_export"
    assert free_charge.charged == Decimal("0")
    assert service.get_balance(USER_ID).balance == Decimal("84")
    loaded = store.get_active_catalog()
    assert loaded is not None
    assert loaded.config["pricing"]["operations"]["completion"]


def test_record_usage_appends_external_usage_without_debiting(store: PostgresStore) -> None:
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(CONFIG)
    service.add_credits(
        USER_ID,
        Decimal("100"),
        entry_type="purchase",
        bucket="purchased",
        idempotency_key="record-only-grant",
    )
    balance_before = service.get_balance(USER_ID).balance
    metrics = UsageMetrics(
        operation="completion",
        measures={"input_tokens": Decimal("2"), "output_tokens": Decimal("4")},
        dimensions={"model": "premium-x"},
    )
    metadata = CreditMetadata.model_validate(
        {
            "reference_type": "provider_request",
            "reference_id": "request-1",
            "provider_request_id": "request-1",
        }
    )

    first = service.record_usage(
        USER_ID,
        metrics,
        idempotency_key="roadmap-1:usage:outline",
        metadata=metadata,
    )
    replay = service.record_usage(
        USER_ID,
        metrics,
        idempotency_key="roadmap-1:usage:outline",
        metadata=metadata,
    )

    assert first.requested == Decimal("16")
    assert first.idempotent is False
    assert replay.usage_id == first.usage_id
    assert replay.idempotent is True
    assert service.get_balance(USER_ID).balance == balance_before

    rows = service.list_usage_charges(USER_ID, limit=200).items
    recorded = [row for row in rows if row.idempotency_key == "roadmap-1:usage:outline"]
    assert len(recorded) == 1
    assert recorded[0].billing_disposition == "record_only"
    assert recorded[0].requested == Decimal("16")
    assert recorded[0].charged == Decimal("0")
    assert recorded[0].allowance_requested == Decimal("0")
    assert recorded[0].allowance_covered == Decimal("0")
    assert recorded[0].metadata is not None
    assert recorded[0].metadata["providerRequestId"] == "request-1"
    now = datetime.now(UTC)
    assert service.spend_by_user(now - timedelta(minutes=5), now + timedelta(minutes=5)) == []

    with pytest.raises(IdempotencyConflictError):
        service.record_usage(
            USER_ID,
            UsageMetrics(
                operation="completion",
                measures={"input_tokens": Decimal("3"), "output_tokens": Decimal("4")},
                dimensions={"model": "premium-x"},
            ),
            idempotency_key="roadmap-1:usage:outline",
            metadata=metadata,
        )

    # Record-only telemetry follows bounded usage retention, while an equally
    # old billable receipt remains permanent accounting evidence.
    service.deduct(
        USER_ID,
        metrics,
        idempotency_key="roadmap-1:billable-retention-control",
    )
    maintenance_now = datetime.now(UTC) + timedelta(days=100)
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT bursar.run_storage_maintenance(%s)",
            [maintenance_now],
        )
        maintenance = cursor.fetchone()[0]  # type: ignore[index]
        assert maintenance["record_only_usage_purged"] == 1
        cursor.execute(
            """
            SELECT idempotency_key, billing_disposition
            FROM bursar.credit_usage_charges
            WHERE idempotency_key IN (%s, %s)
            ORDER BY idempotency_key
            """,
            [
                "roadmap-1:usage:outline",
                "roadmap-1:billable-retention-control",
            ],
        )
        assert cursor.fetchall() == [("roadmap-1:billable-retention-control", "billable")]


def test_lease_settlement_and_refund_follow_revamped_rpc_contracts(store: PostgresStore) -> None:
    config = deepcopy(CONFIG)
    config["entitlements"] = {
        "features": {
            "tutor_chat": {
                "type": "boolean",
                "default": False,
            }
        }
    }
    config["plans"]["pro"].update(
        {
            "allowed_operations": ["completion"],
            "features": {"tutor_chat": True},
            "quotas": {
                "completion_input": {
                    "operation": "completion",
                    "measure": "input_tokens",
                    "limit": "5",
                    "window": {
                        "type": "calendar",
                        "unit": "month",
                        "count": 1,
                        "timezone": "UTC",
                    },
                    "enforcement": "block",
                }
            },
        }
    )
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)
    service.set_user_plan(USER_ID, "pro")
    service.add_credits(
        USER_ID,
        Decimal("100"),
        entry_type="purchase",
        bucket="purchased",
        idempotency_key="lease-contract-grant",
    )
    estimate = UsageMetrics(
        operation="completion",
        measures={"input_tokens": Decimal("5"), "output_tokens": Decimal("2")},
        dimensions={"model": "standard"},
    )
    actual = UsageMetrics(
        operation="completion",
        measures={"input_tokens": Decimal("3"), "output_tokens": Decimal("1")},
        dimensions={"model": "standard"},
    )

    lease = service.reserve(
        USER_ID,
        estimate,
        ReserveOptions(
            operation_type="completion",
            feature="tutor_chat",
            idempotency_key="lease-contract-reserve",
        ),
    )
    assert lease.lease_id is not None
    renewed = service.renew(USER_ID, lease.lease_id, ttl=300)

    # A plan/catalog change after admission must not reprice work already in
    # flight. The lease's immutable revision and rate card own settlement.
    changed_config = deepcopy(config)
    changed_config["pricing"]["rate_cards"]["standard"]["operations"]["completion"]["unmatched"]["charge"][
        "formula"
    ] = "input_tokens * 100 + output_tokens * 100"
    service.catalog.publish_and_activate(changed_config)
    service.set_user_plan(USER_ID, "pro")

    deduction = service.settle(
        USER_ID,
        lease.lease_id,
        actual,
        SettleOptions(
            feature="tutor_chat",
            idempotency_key="lease-contract-settle",
            metadata=CreditMetadata.model_validate(
                {
                    "audit_context": {
                        "future_provider_extension": "y" * 32768,
                    }
                }
            ),
        ),
    )
    assert deduction.entry_id is not None
    refund = service.refund_credits(
        deduction.entry_id,
        reason="integration_test",
        idempotency_key="lease-contract-refund",
    )
    replay = service.refund_credits(
        deduction.entry_id,
        reason="integration_test",
        idempotency_key="lease-contract-refund",
    )

    assert lease.expires_at is not None
    assert renewed.expires_at is not None
    assert deduction.amount == Decimal("4")
    assert deduction.balance_after == Decimal("96")
    assert refund.amount == Decimal("4")
    assert refund.new_balance == Decimal("100")
    assert replay.refund_entry_id == refund.refund_entry_id
    assert service.get_balance(USER_ID).balance == Decimal("100")

    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                length(
                    payload.metadata
                    -> 'audit_context'
                    ->> 'future_provider_extension'
                ),
                ledger.metadata ? 'audit_context',
                quota.metadata ? 'audit_context'
            FROM bursar.usage_charge_payloads AS payload
            JOIN bursar.credit_usage_charges AS charge
              ON charge.id = payload.charge_id
             AND charge.event_at = payload.event_at
            JOIN bursar.credit_ledger_entries AS ledger
              ON ledger.id = charge.ledger_entry_id
            LEFT JOIN bursar.quota_usage_events AS quota
              ON quota.usage_charge_id = charge.id
            WHERE charge.ledger_entry_id = %s
            """,
            [deduction.entry_id],
        )
        provider_extension_length, ledger_has_raw, quota_has_raw = cursor.fetchone()  # type: ignore[reportGeneralTypeIssues]
        cursor.execute(
            """
            SELECT
                COALESCE(sum(event.amount), 0),
                COALESCE(max(quota_window.consumed), 0),
                count(DISTINCT event.event_at)
            FROM bursar.credit_accounts AS account
            LEFT JOIN bursar.quota_usage_events AS event
              ON event.account_id = account.id
             AND event.quota_key = 'completion_input'
            LEFT JOIN bursar.quota_windows AS quota_window
              ON quota_window.account_id = account.id
             AND quota_window.quota_key = 'completion_input'
            WHERE account.subject_id = %s
            """,
            [USER_ID],
        )
        usage_total, cached_consumed, event_instants = cursor.fetchone()  # type: ignore[reportGeneralTypeIssues]

    assert usage_total == Decimal("0")
    assert cached_consumed == Decimal("0")
    assert event_instants == 1
    assert provider_extension_length == 32768
    assert ledger_has_raw is False
    assert quota_has_raw is False


def test_bucket_priority_is_applied_by_postgres_store(store: PostgresStore) -> None:
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(CONFIG)
    service.add_credits(
        USER_ID,
        Decimal("10"),
        entry_type="purchase",
        bucket="grant",
        idempotency_key="spend-order-grant",
    )
    service.add_credits(
        USER_ID,
        Decimal("10"),
        entry_type="purchase",
        bucket="purchased",
        idempotency_key="spend-order-purchased",
    )

    service.deduct(
        USER_ID,
        UsageMetrics(
            operation="completion",
            measures={"input_tokens": Decimal("5"), "output_tokens": Decimal("0")},
            dimensions={"model": "standard"},
        ),
        idempotency_key="new-schema-charge-2",
    )
    buckets = {row.bucket_key: row.balance for row in service.get_bucket_balances(USER_ID).buckets}
    assert buckets["grant"] == Decimal("5")
    assert buckets["purchased"] == Decimal("10")


def test_account_created_grant_program_posts_every_award(
    store: PostgresStore,
) -> None:
    config = deepcopy(CONFIG)
    config["credits"]["grant_programs"] = {
        "welcome": {
            "trigger": "account_created",
            "awards": [
                {
                    "recipient": "subject",
                    "amount": "2",
                    "bucket": "purchased",
                },
                {
                    "recipient": "subject",
                    "amount": "3",
                    "bucket": "purchased",
                },
            ],
            "max_awards_per_subject": 1,
            "idempotency_scope": "subject",
        }
    }
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)

    service.add_credits(
        REPLAY_USER_ID,
        Decimal("1"),
        entry_type="purchase",
        idempotency_key="grant-program-trigger",
    )

    assert service.get_balance(REPLAY_USER_ID).balance == Decimal("1")
    result = Bursar(credit_store=store).accounts.on_account_created(REPLAY_USER_ID, "signup-event")
    assert len(result.grants) == 2
    assert service.get_balance(REPLAY_USER_ID).balance == Decimal("6")
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*)
            FROM bursar.grant_award_executions AS execution
            JOIN bursar.grant_program_events AS event
              ON event.id = execution.grant_event_id
            WHERE event.subject_id = %s
            """,
            [REPLAY_USER_ID],
        )
        assert cursor.fetchone() == (2,)


def test_manual_grant_program_is_exposed_by_python_sdk(store: PostgresStore) -> None:
    config = deepcopy(CONFIG)
    config["credits"]["grant_programs"] = {
        "manual_bonus": {
            "trigger": "manual",
            "awards": [
                {
                    "recipient": "subject",
                    "amount": "4",
                    "bucket": "purchased",
                }
            ],
            "max_awards_per_subject": 1,
            "idempotency_scope": "event",
        }
    }
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(config)
    request = ExecuteGrantProgramRequest(
        trigger="manual",
        program_key="manual_bonus",
        subject_id=USER_ID,
        event_key="manual-event-1",
        metadata=CreditMetadata.model_validate({"campaign": "summer"}),
    )

    awards = service.execute_grant_program(request)
    replay = service.execute_grant_program(request)

    assert len(awards) == 1
    assert awards[0].amount == Decimal("4")
    assert awards[0].recipient_subject_id == USER_ID
    assert awards[0].replayed is False
    assert len(replay) == 1
    assert replay[0].replayed is True
    assert service.get_balance(USER_ID).balance == Decimal("4")


def test_expire_leases_respects_batch_limit(store: PostgresStore) -> None:
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(CONFIG)
    service.add_credits(USER_ID, Decimal("10"), idempotency_key="lease-expiry-credit")
    leases = [
        store.create_lease(
            USER_ID,
            Decimal("2"),
            "completion",
            CreateLeaseOptions(idempotency_key=f"lease-expiry-reserve-{index}", ttl_seconds=60),
        )
        for index in range(2)
    ]
    lease_ids = [lease.lease_id for lease in leases]
    assert all(lease_ids)
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.mutation_context', 'internal', true)")
        cursor.execute(
            """
            UPDATE bursar.credit_leases
            SET created_at = created_at - interval '2 minutes',
                expires_at = now() - interval '1 second'
            WHERE id = ANY(%s::uuid[])
            """,
            [lease_ids],
        )
        assert cursor.rowcount == 2

    assert store.expire_leases(1) == 1
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT status FROM bursar.credit_leases WHERE id = ANY(%s::uuid[])", [lease_ids])
        assert sorted(row[0] for row in cursor.fetchall()) == ["active", "expired"]
    assert store.expire_leases(1) == 1
    assert store.expire_leases(1) == 0
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT status FROM bursar.credit_leases WHERE id = ANY(%s::uuid[])", [lease_ids])
        assert [row[0] for row in cursor.fetchall()] == ["expired", "expired"]


def test_remove_team_member_is_exposed_by_python_store(store: PostgresStore) -> None:
    team = store.create_team(USER_ID, "SDK team", idempotency_key="team:create:sdk")
    store.add_team_member(team.team_id, REPLAY_USER_ID)

    assert store.remove_team_member(team.team_id, REPLAY_USER_ID) is True
    assert store.remove_team_member(team.team_id, REPLAY_USER_ID) is False
    assert store.remove_team_member(team.team_id, USER_ID) is False


def test_team_creation_replay_posts_one_initial_grant(store: PostgresStore) -> None:
    CreditsService(store=store).catalog.publish_and_activate(CONFIG)
    idempotency_key = "team:create:replay"

    first = store.create_team(
        TEAM_REPLAY_OWNER_ID,
        "Replay-safe team",
        Decimal("9.000"),
        idempotency_key=idempotency_key,
    )
    before_replay = _team_creation_snapshot(store.database_url, idempotency_key)
    replay = store.create_team(
        TEAM_REPLAY_OWNER_ID,
        "Replay-safe team",
        Decimal("9"),
        idempotency_key=idempotency_key,
    )

    assert first.idempotent is False
    assert replay.model_copy(update={"idempotent": False}) == first
    assert replay.idempotent is True
    after_replay = _team_creation_snapshot(store.database_url, idempotency_key)
    assert after_replay == before_replay
    assert after_replay["team_id"] == first.team_id
    assert after_replay["name"] == "Replay-safe team"
    assert after_replay["balance"] == Decimal("9.000000")
    assert after_replay["team_count"] == 1
    assert after_replay["member_count"] == 1
    assert after_replay["initial_grant_count"] == 1


def test_team_creation_conflicts_have_no_persistent_side_effects(store: PostgresStore) -> None:
    CreditsService(store=store).catalog.publish_and_activate(CONFIG)
    idempotency_key = "team:create:conflict"
    store.create_team(
        TEAM_REPLAY_OWNER_ID,
        "Conflict-safe team",
        Decimal("7"),
        idempotency_key=idempotency_key,
    )
    before = _team_creation_snapshot(store.database_url, idempotency_key)

    with pytest.raises(StoreError, match=r"^idempotency_conflict$"):
        store.create_team(
            TEAM_REPLAY_OWNER_ID,
            "Changed team",
            Decimal("7"),
            idempotency_key=idempotency_key,
        )
    with pytest.raises(StoreError, match=r"^idempotency_conflict$"):
        store.create_team(
            TEAM_REPLAY_OWNER_ID,
            "Conflict-safe team",
            Decimal("8"),
            idempotency_key=idempotency_key,
        )
    with pytest.raises(StoreError, match=r"^idempotency_conflict$"):
        store.create_team(
            TEAM_CHANGED_OWNER_ID,
            "Conflict-safe team",
            Decimal("7"),
            idempotency_key=idempotency_key,
        )

    assert _team_creation_snapshot(store.database_url, idempotency_key) == before


@pytest.mark.concurrency
def test_concurrent_team_creation_returns_one_logical_team(store: PostgresStore) -> None:
    CreditsService(store=store).catalog.publish_and_activate(CONFIG)
    idempotency_key = "team:create:concurrent"
    worker_count = 12

    results = _run_with_concurrent_stores(
        store.database_url,
        worker_count,
        lambda worker_store, _worker_index: worker_store.create_team(
            TEAM_CONCURRENT_OWNER_ID,
            "Concurrent team",
            Decimal("5"),
            idempotency_key=idempotency_key,
        ),
    )

    assert len({result.team_id for result in results}) == 1
    assert sum(not result.idempotent for result in results) == 1
    assert sum(result.idempotent for result in results) == worker_count - 1
    snapshot = _team_creation_snapshot(store.database_url, idempotency_key)
    assert snapshot["team_id"] == results[0].team_id
    assert snapshot["name"] == "Concurrent team"
    assert snapshot["balance"] == Decimal("5.000000")
    assert snapshot["team_count"] == 1
    assert snapshot["member_count"] == 1
    assert snapshot["initial_grant_count"] == 1


def test_plan_policies_persist_as_typed_references(
    store: PostgresStore,
) -> None:
    config = deepcopy(CONFIG)
    config["pricing"]["operations"]["completion"]["measures"]["calls"] = {"unit": "call"}
    config["credits"]["policies"] = {"line": {"type": "credit_line", "limit": "20"}}
    config["admission"] = {
        "policies": {
            "pro": {
                "max_in_flight": 2,
                "operations": {"completion": {"max_in_flight": 1}},
            }
        }
    }
    config["plans"]["pro"].update(
        {
            "credit_policy": "line",
            "admission_policy": "pro",
            "quotas": {
                "completion_calls": {
                    "operation": "completion",
                    "measure": "calls",
                    "limit": "5",
                    "window": {
                        "type": "rolling",
                        "duration": {"unit": "hour", "count": 1},
                    },
                    "enforcement": "block",
                }
            },
        }
    )

    CreditsService(store=store).catalog.publish_and_activate(config)

    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT credit_policy_key, admission_policy_key
            FROM bursar.catalog_plans
            WHERE plan_key = 'pro'
              AND catalog_revision_id = (
                SELECT id
                FROM bursar.catalog_revisions
                WHERE status = 'active'
              )
            """
        )
        assert cursor.fetchone() == ("line", "pro")

        cursor.execute(
            """
            SELECT operation_key, measure_key, quota_limit, window_policy, enforcement
            FROM bursar.catalog_plan_quotas
            WHERE plan_key = 'pro'
              AND quota_key = 'completion_calls'
              AND catalog_revision_id = (
                SELECT id
                FROM bursar.catalog_revisions
                WHERE status = 'active'
              )
            """
        )
        operation, measure, quota_limit, window, enforcement = cursor.fetchone()  # type: ignore[reportGeneralTypeIssues]

    assert operation == "completion"
    assert measure == "calls"
    assert quota_limit == Decimal("5")
    assert window == {
        "type": "rolling",
        "duration": {"unit": "hour", "count": 1},
    }
    assert enforcement == "block"


def test_credit_client_preserves_exact_json_numeric_values(store: PostgresStore) -> None:
    rows = store._client.query("SELECT '{\"amount\": 9007199254740993.123456}'::jsonb AS value")
    assert rows[0]["value"]["amount"] == Decimal("9007199254740993.123456")
    assert isinstance(rows[0]["value"]["amount"], Decimal)


def test_team_rpc_rejects_tiny_negative_before_rounding(store: PostgresStore) -> None:
    team = store.create_team(USER_ID, "Negative team", idempotency_key="team:negative:create")
    with psycopg2.connect(store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s::uuid, 'test')", (TEST_TENANT_ID,))
        cursor.execute(
            "SELECT error_code FROM bursar.deduct_team(%s::uuid, %s::uuid, %s::numeric, %s, %s, %s::jsonb)",
            (team.team_id, USER_ID, Decimal("-0.0000001"), "team:negative:charge", "completion", "{}"),
        )
        assert cursor.fetchone() == ("invalid_request",)
        cursor.execute(
            "SELECT count(*) FROM bursar.credit_team_usage_charges WHERE team_id = %s AND idempotency_key = %s",
            (team.team_id, "team:negative:charge"),
        )
        assert cursor.fetchone() == (0,)
    balance = store.get_team_balance(team.team_id)
    assert balance is not None and balance.balance == Decimal("0")


def test_reverse_usage_charge_sdk_replays_and_rejects_conflicts(store: PostgresStore) -> None:
    user_id = str(uuid4())
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(deepcopy(CONFIG))
    service.add_credits(user_id, Decimal("5"), entry_type="purchase", idempotency_key="reversal-fund")
    charge = store.deduct_with_allowance(
        user_id, Decimal("1"), operation="completion", idempotency_key="reversal-charge"
    )
    receipt = service.get_operation_receipt(user_id, "reversal-charge", "charge")
    assert receipt is not None and receipt.usage_charge_id == charge.usage_charge_id
    result = service.reverse_usage_charge(user_id, receipt.usage_charge_id, "reversal-key", reason="failed job")
    assert result.refunded_amount == Decimal("1") and not result.replayed
    replay = service.reverse_usage_charge(user_id, receipt.usage_charge_id, "reversal-key", reason="failed job")
    assert replay.replayed and replay.reversal_id == result.reversal_id
    with pytest.raises(IdempotencyConflictError, match="idempotency_conflict"):
        service.reverse_usage_charge(user_id, receipt.usage_charge_id, "different-key", reason="failed job")


def test_reverse_zero_usage_charge_without_ledger_entry(store: PostgresStore) -> None:
    user_id = str(uuid4())
    service = CreditsService(store=store)
    service.catalog.publish_and_activate(deepcopy(CONFIG))
    charge = store.deduct_with_allowance(
        user_id, Decimal("0"), operation="completion", idempotency_key="zero-reversal-charge"
    )
    assert charge.usage_charge_id is not None and charge.entry_id is None
    reversal = service.reverse_usage_charge(user_id, charge.usage_charge_id, "zero-reversal")
    assert reversal.refund_entry_id is None
    assert reversal.refunded_amount == 0
    assert not reversal.replayed

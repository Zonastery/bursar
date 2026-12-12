"""Real-PostgreSQL tests for tenant-scoped outbox recovery."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import psycopg2
import pytest

from bursar.errors import StoreError
from bursar.shared.postgres_client import PostgresClient
from bursar.storage import OutboxDeadLetterListOptions
from bursar.storage.postgres_repository import PostgresStorageRepository
from tests.conftest import TEST_TENANT_ID

pytestmark = [pytest.mark.integration]

OTHER_TENANT_ID = "00000000-0000-0000-0000-000000000002"


def _seed_dead_letters(pg_database_url: str) -> list[str]:
    event_ids: list[str] = []
    created_at = datetime(2026, 8, 10, tzinfo=UTC)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT bursar.create_tenant(%s::uuid, %s::text, %s::text, 'test')",
            (OTHER_TENANT_ID, "outbox-other", "Outbox other tenant"),
        )
        for index in range(2):
            cursor.execute(
                """
                INSERT INTO bursar.event_outbox(
                    tenant_id,
                    topic,
                    aggregate_type,
                    aggregate_id,
                    idempotency_key,
                    status,
                    attempt_count,
                    last_error,
                    created_at
                )
                VALUES (
                    %s::uuid,
                    'usage.charge_recorded',
                    'credit_usage_charge',
                    %s::uuid,
                    %s::text,
                    'dead_letter',
                    10,
                    'outbox_delivery_failed:RuntimeError',
                    %s::timestamptz
                )
                RETURNING id
                """,
                (
                    TEST_TENANT_ID,
                    str(uuid4()),
                    f"outbox-recovery-{index}",
                    created_at,  # Tied timestamps must page by event ID.
                ),
            )
            row = cursor.fetchone()
            assert row is not None
            event_ids.append(str(row[0]))

        cursor.execute(
            """
            INSERT INTO bursar.event_outbox(
                tenant_id,
                topic,
                aggregate_type,
                aggregate_id,
                idempotency_key,
                status,
                attempt_count,
                last_error
            )
            VALUES (
                %s::uuid,
                'usage.charge_recorded',
                'credit_usage_charge',
                %s::uuid,
                'outbox-other-tenant',
                'dead_letter',
                10,
                'outbox_delivery_failed:RuntimeError'
            )
            """,
            (OTHER_TENANT_ID, str(uuid4())),
        )
    return event_ids


def test_outbox_stats_requires_an_active_tenant_even_for_an_empty_queue(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SAVEPOINT unbound")
        with pytest.raises(psycopg2.errors.InvalidAuthorizationSpecification):
            cursor.execute("SELECT * FROM bursar.outbox_stats")
        cursor.execute("ROLLBACK TO SAVEPOINT unbound")
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute("SELECT * FROM bursar.outbox_stats")
        assert cursor.fetchall() == [(TEST_TENANT_ID, 0, 0, 0, 0, None)]
        cursor.execute("SELECT bursar.set_tenant_status(%s, 'suspended')", (TEST_TENANT_ID,))
        with pytest.raises(psycopg2.Error) as inactive:
            cursor.execute("SELECT * FROM bursar.outbox_stats")
        assert inactive.value.pgcode == "PZ001"


def test_batch_claims_are_independent_and_expire_within_a_transaction(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute(
            """
            INSERT INTO bursar.event_outbox(topic, aggregate_type, aggregate_id, idempotency_key)
            SELECT 'test', 'test', gen_random_uuid(), i::text FROM generate_series(1, 2) AS i
            """
        )
        cursor.execute("SELECT event_id, claim_token FROM bursar.claim_outbox_events(2, 60) ORDER BY event_id")
        (first, token), (second, other_token) = cursor.fetchall()
        assert token != other_token
        cursor.execute("SELECT bursar.complete_outbox_event(%s, %s)", (second, token))
        assert cursor.fetchone() == (False,)

        # Simulate a deadline after the transaction started but before the next statement.
        cursor.execute("UPDATE bursar.event_outbox SET available_at = clock_timestamp() WHERE id = %s", (first,))
        cursor.execute("SET LOCAL ROLE bursar_operator")
        cursor.execute("SELECT bursar.renew_tenant_outbox_claim(%s, %s, %s, 30)", (TEST_TENANT_ID, first, token))
        assert cursor.fetchone() == (False,)
        cursor.execute("SELECT bursar.complete_outbox_event(%s, %s)", (first, token))
        assert cursor.fetchone() == (False,)
        cursor.execute("SELECT bursar.fail_outbox_event(%s, %s, 'test:expired')", (first, token))
        assert cursor.fetchone() == (False,)
        cursor.execute("SELECT event_id, claim_token <> %s FROM bursar.claim_outbox_events()", (token,))
        assert cursor.fetchall() == [(first, True)]


def test_recovery_cursor_requeue_renewal_and_tenant_boundary(pg_database_url: str) -> None:
    event_ids = _seed_dead_letters(pg_database_url)
    client = PostgresClient(
        pg_database_url,
        tenant_id=TEST_TENANT_ID,
        provider_environment="test",
        access_role="bursar_operator",
        max_connections=2,
    )
    repository = PostgresStorageRepository(client.query, TEST_TENANT_ID)
    try:
        stats = repository.stats()
        assert stats.pending_count == 0
        assert stats.dead_letter_count == 2

        first_page = repository.list_dead_letters(OutboxDeadLetterListOptions(limit=1))
        assert [item.event_id for item in first_page.items] == [event_ids[0]]
        assert first_page.next_cursor is not None
        second_page = repository.list_dead_letters(OutboxDeadLetterListOptions(limit=1, cursor=first_page.next_cursor))
        assert [item.event_id for item in second_page.items] == [event_ids[1]]
        assert second_page.next_cursor is None

        assert repository.requeue(event_ids[0]) is True
        assert repository.requeue(event_ids[0]) is False
        after_requeue = repository.stats()
        assert after_requeue.pending_count == 1
        assert after_requeue.dead_letter_count == 1

        # Without any SDK predicates, the pending row and the other tenant's
        # dead letter must both be invisible. Counts still cover the whole tenant.
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE bursar_operator")
            cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
            cursor.execute("SELECT id::text, status FROM bursar.event_outbox")
            assert cursor.fetchall() == [(event_ids[1], "dead_letter")]
            cursor.execute("SELECT pending_count, dead_letter_count FROM bursar.outbox_stats")
            assert cursor.fetchall() == [(1, 1)]
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute("SELECT payload FROM bursar.event_outbox")

        claimed = repository.claim(["usage.charge_recorded"], 1, 1)
        assert [item.event_id for item in claimed] == [event_ids[0]]
        assert repository.renew(claimed[0], 60) is True
        assert repository.complete(claimed[0]) is True
        assert repository.complete(claimed[0]) is False

        assert repository.requeue(event_ids[1]) is True
        retry = repository.claim(["usage.charge_recorded"], 1, 60)
        assert [item.event_id for item in retry] == [event_ids[1]]
        assert repository.fail(retry[0], "outbox_delivery_failed:RuntimeError", 0, 1) is True
        assert repository.stats().dead_letter_count == 1

        cross_tenant_repository = PostgresStorageRepository(client.query, OTHER_TENANT_ID)
        with pytest.raises(StoreError) as wrong_tenant_page:
            cross_tenant_repository.list_dead_letters()
        assert wrong_tenant_page.value.details is not None
        assert wrong_tenant_page.value.details["sql_state"] == "42501"
        with pytest.raises(StoreError, match="PostgreSQL query failed") as error_info:
            cross_tenant_repository.stats()
        assert error_info.value.code == "STORE_ERROR"
        assert error_info.value.details is not None
        assert error_info.value.details["sql_state"] == "42501"
        assert error_info.value.retryable is False
        assert error_info.value.indeterminate is False
    finally:
        client.close()

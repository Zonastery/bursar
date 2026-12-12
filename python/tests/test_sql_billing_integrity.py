"""Persistence boundaries for billing claims and refund replays."""

import psycopg2
import pytest

from bursar.credits.service import CreditsService
from tests.conftest import TEST_TENANT_ID
from tests.test_commerce_integration import CONFIG, USER_ID

pytestmark = pytest.mark.integration


def _bind_client(cursor: psycopg2.extensions.cursor) -> None:
    cursor.execute("SET LOCAL ROLE bursar_client")
    cursor.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
    cursor.execute("SET LOCAL bursar.provider_environment = 'test'")


def test_recharge_quote_covers_the_requested_quantity_and_survives_retry(pg_database_url, pg_store):
    CreditsService(store=pg_store).catalog.publish_and_activate(CONFIG)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind_client(cursor)
        cursor.execute(
            """
            SELECT bursar.upsert_auto_recharge_profile(
                %s, true, 'stripe', id, 3, 1000, 3, 'day', 30, 'rolling', 'UTC'
            )
            FROM bursar.catalog_topups WHERE topup_key = 'standard_topup'
            """,
            (USER_ID,),
        )
        assert cursor.fetchone() == (True,)
        for key in ("original", "original", "new-key"):
            cursor.execute(
                """
                SELECT idempotency_key, quoted_amount_minor, currency
                FROM bursar.claim_auto_recharge_attempt(%s, %s, 'price_topup_500', 3, 'standard_topup')
                """,
                (USER_ID, key),
            )
            assert cursor.fetchall() == [("original", 1500, "USD")]


def test_stale_pending_refund_cannot_reserve_money_after_failure(pg_database_url):
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind_client(cursor)
        cursor.execute(
            """
            SELECT bursar.upsert_billing_payment(
                %s, 'stripe', 'pay', 100, 10, 'USD', 'subscription', 'succeeded', now(), NULL, '{}'
            )
            """,
            (USER_ID,),
        )
        refund = """
            SELECT bursar.upsert_billing_refund(
                'stripe', 'pay', %s, 110, %s, NULL, %s, %s, 'USD', '{}'
            )
        """
        for key, status, day in (
            ("first", "pending", 1),
            ("first", "failed", 2),
            ("replacement", "succeeded", 3),
            ("first", "pending", 1),
        ):
            cursor.execute(refund, (key, status, f"2026-01-{day:02d}T00:00:00Z", USER_ID))
            assert cursor.fetchone() == ("refund_recorded",)
        with pytest.raises(psycopg2.errors.CheckViolation, match="refund exceeds payment"):
            cursor.execute(refund, ("extra", "pending", "2026-01-04T00:00:00Z", USER_ID))

"""Real-database regressions for lot provenance, debt, and clawbacks."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
from threading import Barrier
from typing import Any
from uuid import uuid4

import psycopg2
import pytest
from psycopg2.extras import Json

from bursar.config import canonical_bursar_config_dict
from tests.conftest import TEST_TENANT_ID
from tests.test_store_integration import CONFIG

pytestmark = pytest.mark.integration


def _bind(cursor: Any) -> None:
    cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))


def _catalog(cursor: Any, credit_line: int = 0) -> None:
    config = deepcopy(CONFIG)
    if credit_line:
        config["plans"]["pro"]["credit_line"] = str(credit_line)
    cursor.execute(
        "SELECT bursar.publish_and_activate_catalog(1, %s, 'lots')", (Json(canonical_bursar_config_dict(config)),)
    )


def _post(cursor: Any, subject: str, kind: str, amount: int, key: str, bucket: str = "purchased") -> str:
    cursor.execute(
        "SELECT entry_id, error_code FROM bursar.post_credit(%s, %s, %s, 'test', %s, p_bucket_key => %s)",
        (subject, kind, amount, key, bucket),
    )
    entry, error = cursor.fetchone()
    assert error is None
    return str(entry)


def _clawback(cursor: Any, source: str, amount: int, key: str = "claw") -> tuple:
    cursor.execute(
        "SELECT entry_id, balance_after, error_code FROM bursar.clawback_credit_source(%s, %s, %s)",
        (source, amount, key),
    )
    return cursor.fetchone()


def _expire(cursor: Any, source: str) -> None:
    cursor.execute("SELECT set_config('bursar.mutation_context', 'internal', true)")
    cursor.execute(
        "UPDATE bursar.credit_lots SET expires_at = now() - interval '1 second' WHERE source_entry_id = %s", (source,)
    )


def test_spent_purchase_clawback_consumes_other_lots_before_expiry(pg_database_url: str) -> None:
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind(cursor)
        _catalog(cursor)
        source = _post(cursor, subject, "purchase", 100, "purchase")
        _post(cursor, subject, "usage", -100, "usage")
        other = _post(cursor, subject, "grant", 100, "other")
        assert _clawback(cursor, source, 100)[1:] == (Decimal(0), None)
        _expire(cursor, other)
        cursor.execute("SELECT expired_count, expired_amount FROM bursar.sweep_expired_lots()")
        assert cursor.fetchone() == (0, Decimal(0))
        cursor.execute("SELECT balance FROM bursar.credit_accounts WHERE subject_id = %s", (subject,))
        assert cursor.fetchone() == (Decimal(0),)


def test_clawback_prefers_source_then_spend_order_and_debt(pg_database_url: str) -> None:
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind(cursor)
        _catalog(cursor)
        source = _post(cursor, subject, "purchase", 100, "purchase")
        _post(cursor, subject, "usage", -80, "usage")
        grant = _post(cursor, subject, "grant", 30, "grant", "grant")
        other = _post(cursor, subject, "purchase", 10, "other")
        entry, balance, error = _clawback(cursor, source, 100)
        assert (balance, error) == (Decimal(-40), None)
        cursor.execute(
            """
            SELECT lot.source_entry_id, allocation.amount FROM bursar.credit_lot_allocations AS allocation
            JOIN bursar.credit_lots AS lot ON lot.id = allocation.lot_id
            WHERE allocation.debit_entry_id = %s ORDER BY allocation.id
        """,
            (entry,),
        )
        assert cursor.fetchall() == [(source, Decimal(20)), (grant, Decimal(30)), (other, Decimal(10))]


@pytest.mark.parametrize("removal", ["swept", "due", "revoked"])
def test_expired_or_revoked_source_cannot_be_taken_again(pg_database_url: str, removal: str) -> None:
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind(cursor)
        _catalog(cursor)
        source = _post(cursor, subject, "purchase", 100, "purchase")
        if removal == "revoked":
            cursor.execute("SELECT revoked FROM bursar.revoke_subject_credits_by_operation(%s, 'test')", (subject,))
            assert cursor.fetchone() == (Decimal(100),)
        else:
            _expire(cursor, source)
            if removal == "swept":
                cursor.execute("SELECT expired_amount FROM bursar.sweep_expired_lots()")
                assert cursor.fetchone() == (Decimal(100),)
        cursor.execute("SELECT bursar.credit_source_clawback_available(%s)", (source,))
        assert cursor.fetchone() == (Decimal(0),)
        assert _clawback(cursor, source, 100)[1:] == (Decimal(0), "clawback_exceeds_credit_source")


def test_pseudonymized_source_clawback_expires_due_lots(pg_database_url: str) -> None:
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind(cursor)
        _catalog(cursor)
        source = _post(cursor, subject, "purchase", 100, "purchase")
        _post(cursor, subject, "usage", -70, "usage")
        _post(cursor, subject, "grant", 100, "other")
        _expire(cursor, source)
        cursor.execute("SELECT bursar.pseudonymize_financial_subject(%s)", (subject,))
        assert cursor.fetchone() == (True,)
        assert _clawback(cursor, source, 70)[1:] == (Decimal(30), None)
        cursor.execute("SELECT balance FROM bursar.credit_accounts WHERE subject_id = %s", (subject,))
        assert cursor.fetchone() == (Decimal(30),)


def test_partial_usage_refunds_repay_debt_before_lot_restoration(pg_database_url: str) -> None:
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind(cursor)
        _catalog(cursor)
        source = _post(cursor, subject, "purchase", 100, "purchase")
        usage = _post(cursor, subject, "usage", -50, "usage")
        assert _clawback(cursor, source, 80)[1:] == (Decimal(-30), None)
        cursor.execute(
            "SELECT balance_after, error_code FROM bursar.refund_credit_by_entry(%s, 20, 'refund-1')", (usage,)
        )
        assert cursor.fetchone() == (Decimal(-10), None)
        cursor.execute("SELECT count(*) FROM bursar.credit_lot_restorations")
        assert cursor.fetchone() == (0,)
        cursor.execute(
            "SELECT balance_after, error_code FROM bursar.refund_credit_by_entry(%s, 30, 'refund-2')", (usage,)
        )
        assert cursor.fetchone() == (Decimal(20), None)
        cursor.execute("SELECT sum(amount) FROM bursar.credit_lot_restorations")
        assert cursor.fetchone() == (Decimal(20),)


def test_reversing_clawback_restores_its_original_lots_in_reverse_order(pg_database_url: str) -> None:
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind(cursor)
        _catalog(cursor)
        source = _post(cursor, subject, "purchase", 100, "purchase")
        _post(cursor, subject, "usage", -80, "usage")
        other = _post(cursor, subject, "grant", 100, "other", "grant")
        clawback, balance, error = _clawback(cursor, source, 100)
        assert (balance, error) == (Decimal(20), None)
        cursor.execute(
            "SELECT entry_id, balance_after, error_code FROM bursar.refund_credit_by_entry(%s, NULL, 'won')",
            (clawback,),
        )
        row = cursor.fetchone()
        assert row is not None
        refund, balance, error = row
        assert (balance, error) == (Decimal(120), None)
        cursor.execute(
            """SELECT lot.source_entry_id, restoration.amount
               FROM bursar.credit_lot_restorations AS restoration
               JOIN bursar.credit_lots AS lot ON lot.id = restoration.lot_id
               JOIN bursar.credit_lot_allocations AS allocation ON allocation.id = restoration.original_allocation_id
               WHERE restoration.refund_entry_id = %s ORDER BY allocation.id DESC""",
            (refund,),
        )
        assert cursor.fetchall() == [(other, Decimal(80)), (source, Decimal(20))]


def test_credit_line_refund_and_purchase_repayment_clawback(pg_database_url: str) -> None:
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind(cursor)
        _catalog(cursor, credit_line=100)
        cursor.execute("SELECT id FROM bursar.catalog_plans WHERE plan_key = 'pro'")
        row = cursor.fetchone()
        assert row is not None
        plan = row[0]
        cursor.execute("SELECT bursar.assign_plan(%s, %s, now())", (subject, plan))
        _post(cursor, subject, "grant", 20, "grant")
        usage = _post(cursor, subject, "usage", -50, "usage")
        purchase = _post(cursor, subject, "purchase", 10, "purchase")
        assert _clawback(cursor, purchase, 10)[1:] == (Decimal(-30), None)
        cursor.execute(
            "SELECT balance_after, error_code FROM bursar.refund_credit_by_entry(%s, 50, 'refund')", (usage,)
        )
        assert cursor.fetchone() == (Decimal(20), None)
        cursor.execute("SELECT sum(amount) FROM bursar.credit_lot_restorations")
        assert cursor.fetchone() == (Decimal(20),)


def test_clawback_and_charge_serialize(pg_database_url: str) -> None:
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind(cursor)
        _catalog(cursor)
        source = _post(cursor, subject, "purchase", 100, "purchase")
        _post(cursor, subject, "grant", 100, "grant")
    barrier = Barrier(2)

    def run(clawback: bool) -> None:
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind(cursor)
            barrier.wait(timeout=10)
            if clawback:
                assert _clawback(cursor, source, 50)[2] is None
            else:
                _post(cursor, subject, "usage", -50, "concurrent")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run, [True, False]))
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind(cursor)
        cursor.execute("SELECT balance FROM bursar.credit_accounts WHERE subject_id = %s", (subject,))
        assert cursor.fetchone() == (Decimal(100),)

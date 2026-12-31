"""Account locking makes charge cancellation conclusive against late posts."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg2
import pytest

from tests.conftest import TEST_TENANT_ID

pytestmark = pytest.mark.integration


def _bind(cur):
    cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
    cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
    cur.execute("SET LOCAL ROLE bursar_client")


def test_cancel_and_charge_race_serializes(pg_database_url):
    subject = str(uuid4())
    barrier = Barrier(2)

    def cancel():
        with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
            _bind(cur)
            barrier.wait(timeout=10)
            cur.execute("SELECT bursar.cancel_missing_charge(%s, 'job')", (subject,))
            return cur.fetchone()[0]

    def post():
        with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
            _bind(cur)
            barrier.wait(timeout=10)
            cur.execute(
                "SELECT charge_id, error_code FROM bursar.post_usage(%s, 'job', 0, 'job', 'record_only')", (subject,)
            )
            return cur.fetchone()

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancelled = pool.submit(cancel)
        posted = pool.submit(post)
        outcome, (charge, error) = cancelled.result(), posted.result()
    assert (outcome == "cancelled" and charge is None and error == "operation_cancelled") or (
        outcome == "recorded" and charge is not None and error is None
    )
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        _bind(cur)
        cur.execute("SELECT bursar.cancel_missing_charge(%s, 'job')", (subject,))
        assert cur.fetchone()[0] == outcome
        if outcome == "cancelled":
            cur.execute("SELECT error_code FROM bursar.post_usage(%s, 'job', 0, 'job', 'record_only')", (subject,))
            assert cur.fetchone()[0] == "operation_cancelled"
        with pytest.raises(psycopg2.Error):
            cur.execute("SELECT bursar.cancel_missing_charge(%s, NULL)", (subject,))


def test_cancellation_is_tenant_scoped_and_private(pg_database_url):
    subject, tenant = str(uuid4()), str(uuid4())
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL ROLE bursar_operator")
        cur.execute("SELECT bursar.create_tenant(%s, %s, 'Other', 'test')", (tenant, "cancellation-" + tenant))
        cur.execute("RESET ROLE")
        _bind(cur)
        cur.execute("SELECT bursar.cancel_missing_charge(%s, 'same-key')", (subject,))
        assert cur.fetchone()[0] == "cancelled"
        cur.execute("SELECT has_table_privilege('bursar_client', 'bursar.cancelled_charge_keys', 'SELECT')")
        assert cur.fetchone()[0] is False
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (tenant,))
        cur.execute(
            "SELECT charge_id, error_code FROM bursar.post_usage(%s, 'job', 0, 'same-key', 'record_only')", (subject,)
        )
        charge, error = cur.fetchone()
        assert charge is not None and error is None
        cur.execute("SELECT bursar.cancel_missing_charge(%s, 'same-key')", (subject,))
        assert cur.fetchone()[0] == "recorded"

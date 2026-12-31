"""Paid charges respect the current credit line after deferred policies are enabled."""

from uuid import uuid4

import psycopg2
import pytest

from tests.conftest import TEST_TENANT_ID
from tests.test_deferred_settlement_sql import _config, _publish

pytestmark = pytest.mark.integration


def test_paid_charges_continue_within_the_credit_line(pg_database_url):
    subject = str(uuid4())
    config = _config(True)
    config["credits"]["policies"] = {"line": {"type": "credit_line", "limit": "10"}}
    config["plans"]["pro"]["credit_policy"] = "line"
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        _publish(cur, config, subject)
        for key, amount in (("first", 6), ("within-line", 7)):
            cur.execute(
                "SELECT error_code FROM bursar.post_usage(%s, 'completion', %s, %s, 'billable')",
                (subject, amount, key),
            )
            assert cur.fetchone() == (None,)
        cur.execute("SELECT available FROM bursar.get_credit_state(%s)", (subject,))
        assert cur.fetchone()[0] == -10
        cur.execute(
            "SELECT error_code FROM bursar.post_usage(%s, 'completion', 1, 'over-line', 'billable')", (subject,)
        )
        assert cur.fetchone() == ("insufficient_credits",)

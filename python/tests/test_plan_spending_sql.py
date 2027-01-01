"""Database-owned plan admission and settlement regressions."""

from copy import deepcopy
from uuid import uuid4

import psycopg2
import pytest
from psycopg2.extras import Json

from bursar.config import canonical_bursar_config_dict
from tests.conftest import TEST_TENANT_ID
from tests.test_store_integration import CONFIG

pytestmark = pytest.mark.integration


def _config():
    config = deepcopy(CONFIG)
    config["plans"]["pro"]["allowed_operations"] = ["completion"]
    return config


def _publish(cur, config, subject):
    cur.execute(
        "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'spending-test')",
        (Json(canonical_bursar_config_dict(config)),),
    )
    revision = cur.fetchone()[0]
    cur.execute("SELECT id FROM bursar.catalog_plans WHERE catalog_revision_id = %s AND plan_key = 'pro'", (revision,))
    cur.execute("SELECT bursar.assign_plan(%s, %s, now())", (subject, cur.fetchone()[0]))


def _lease(cur, subject, key, operation="completion", amount=0):
    cur.execute(
        "SELECT lease_id, error_code, minimum_balance, reserved_amount "
        "FROM bursar.create_lease_for_operation(%s, %s, %s, %s)",
        (subject, operation, amount, key),
    )
    row = cur.fetchone()
    assert row is not None
    return row


def _bind(cur):
    cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
    cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")


def test_operation_pools_are_separate(pg_database_url):
    subject = str(uuid4())
    config = _config()
    config["pricing"]["operations"]["a"] = {"measures": {}}
    config["pricing"]["rate_cards"]["standard"]["operations"]["a"] = {"charge": 0}
    config["plans"]["pro"]["allowed_operations"] = ["completion", "a"]
    config["plans"]["pro"]["concurrency"] = {"max_in_flight": 2, "operations": {"a": 1}}
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        _bind(cur)
        _publish(cur, config, subject)
        cur.execute("SET LOCAL ROLE bursar_client")
        for key, operation, expected in (
            ("a1", "a", None),
            ("b1", "completion", None),
            ("b2", "completion", None),
            ("a2", "a", "concurrency_limit"),
            ("b3", "completion", "concurrency_limit"),
        ):
            assert _lease(cur, subject, key, operation)[1] == expected


def test_planless_has_zero_floor_and_no_cap(pg_database_url):
    subject = str(uuid4())
    other = str(uuid4())
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        _bind(cur)
        _publish(cur, _config(), other)
        cur.execute("SET LOCAL ROLE bursar_client")
        for index in range(3):
            lease, error, floor, _ = _lease(cur, subject, f"zero-{index}")
            assert lease and error is None and floor == 0
        assert _lease(cur, subject, "paid", amount=1)[1] == "insufficient_credits"


def test_usage_can_use_credit_line_but_adjustments_cannot(pg_database_url):
    subject = str(uuid4())
    config = _config()
    config["plans"]["pro"]["credit_line"] = "10"
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        _bind(cur)
        _publish(cur, config, subject)
        cur.execute("SET LOCAL ROLE bursar_client")
        cur.execute("SELECT error_code FROM bursar.post_credit(%s, 'adjustment', -1, 'admin', 'admin')", (subject,))
        assert cur.fetchone() == ("insufficient_credits",)
        cur.execute("SELECT error_code FROM bursar.post_credit(%s, 'usage', -10, 'usage', 'usage')", (subject,))
        assert cur.fetchone() == (None,)
        cur.execute("SELECT error_code FROM bursar.post_credit(%s, 'usage', -1, 'usage', 'over')", (subject,))
        assert cur.fetchone() == ("insufficient_credits",)


def test_settlement_overrun_and_purchase_repayment(pg_database_url):
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        _bind(cur)
        _publish(cur, _config(), subject)
        cur.execute("SET LOCAL ROLE bursar_client")
        cur.execute("SELECT error_code FROM bursar.post_credit(%s, 'purchase', 3, 'purchase', 'seed')", (subject,))
        assert cur.fetchone() == (None,)
        lease, error, floor, _ = _lease(cur, subject, "reserve", amount=2)
        assert lease and error is None and floor == 0
        cur.execute(
            "SELECT settled_amount, error_code FROM bursar.settle_lease(%s, %s, 20, 'settle')", (subject, lease)
        )
        assert cur.fetchone() == (20, None)
        cur.execute("SELECT balance FROM bursar.get_credit_state(%s)", (subject,))
        assert cur.fetchone() == (-17,)
        assert _lease(cur, subject, "free-after-debt")[1] is None
        assert _lease(cur, subject, "paid-after-debt", amount=1)[1] == "insufficient_credits"
        cur.execute(
            "SELECT balance_after, error_code FROM bursar.post_credit(%s, 'purchase', 20, 'purchase', 'repay')",
            (subject,),
        )
        assert cur.fetchone() == (3, None)


def test_sql_rejects_unknown_concurrency_operation(pg_database_url):
    config = canonical_bursar_config_dict(_config())
    config["plans"]["pro"]["concurrency"] = {"operations": {"missing": 1}}
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        _bind(cur)
        with pytest.raises(psycopg2.Error, match="unknown operation"):
            cur.execute("SELECT bursar.publish_and_activate_catalog(1, %s)", (Json(config),))

"""Failed-usage reversal contract against disposable PostgreSQL."""

from copy import deepcopy
from decimal import Decimal
from uuid import uuid4

import psycopg2
import pytest
from psycopg2.extras import Json

from tests.conftest import TEST_TENANT_ID
from tests.test_store_integration import CONFIG

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(("admin_amount", "expected"), [(1, 1), (2, 0)])
def test_mixed_funding_quota_partial_refund_and_replay(pg_database_url: str, admin_amount: int, expected: int) -> None:
    config = deepcopy(CONFIG)
    config["plans"]["pro"]["allowed_operations"] = ["completion"]
    config["plans"]["pro"]["credit_allowance"] = {
        "amount": "3",
        "priority": 5,
        "window": {"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"},
    }
    config["plans"]["pro"]["quotas"] = {
        "completion": {
            "operation": "completion",
            "measure": "input_tokens",
            "limit": "10",
            "window": {"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"},
            "enforcement": "block",
        }
    }
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        cur.execute(
            "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'reverse-test')", (Json(config),)
        )
        revision = cur.fetchone()[0]
        cur.execute(
            "SELECT id FROM bursar.catalog_plans WHERE catalog_revision_id = %s AND plan_key = 'pro'", (revision,)
        )
        plan = cur.fetchone()[0]
        cur.execute("SELECT bursar.assign_plan(%s, %s, now(), NULL)", (subject, plan))
        cur.execute("SELECT error_code FROM bursar.post_credit(%s, 'grant', 10, 'seed', 'seed')", (subject,))
        assert cur.fetchone() == (None,)
        cur.execute(
            "SELECT charge_id, ledger_entry_id, allowance_covered, error_code "
            "FROM bursar.post_usage(%s, 'completion', 5, 'job', 'billable', "
            "p_measures => '{\"input_tokens\": 2}'::jsonb)",
            (subject,),
        )
        charge, ledger, allowance, error = cur.fetchone()
        assert error is None and allowance == 3 and ledger is not None
        # Rollout changes plan/revision on cached windows but preserves their ids.
        config["plans"]["pro"]["display_name"] = "Pro revised"
        cur.execute(
            "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'reverse-test-next')", (Json(config),)
        )
        next_revision = cur.fetchone()[0]
        cur.execute(
            "SELECT id FROM bursar.catalog_plans WHERE catalog_revision_id = %s AND plan_key = 'pro'", (next_revision,)
        )
        next_plan = cur.fetchone()[0]
        cur.execute("SELECT id FROM bursar.credit_accounts WHERE subject_id = %s", (subject,))
        account = cur.fetchone()[0]
        cur.execute("SET LOCAL ROLE bursar_runtime")
        cur.execute("SELECT bursar.carry_catalog_plan_revision_state(%s, %s, %s)", (account, plan, next_plan))
        cur.execute("RESET ROLE")
        cur.execute(
            "SELECT amount, error_code FROM bursar.refund_credit_by_entry(%s, %s, 'admin')",
            (ledger, admin_amount),
        )
        assert cur.fetchone() == (Decimal(admin_amount), None)
        cur.execute("SELECT * FROM bursar.reverse_usage_charge(%s, %s, 'reverse', 'failed')", (subject, charge))
        first = cur.fetchone()
        assert first[0] and bool(first[1]) == bool(expected)
        assert first[2:] == (Decimal(expected), Decimal(3), False, None)
        cur.execute("SELECT * FROM bursar.reverse_usage_charge(%s, %s, 'reverse', 'failed')", (subject, charge))
        replay = cur.fetchone()
        assert replay[:4] == first[:4] and replay[4:] == (True, None)
        cur.execute(
            "SELECT error_code FROM bursar.reverse_usage_charge(%s, %s, 'reverse', 'changed')", (subject, charge)
        )
        assert cur.fetchone() == ("idempotency_conflict",)
        cur.execute("SELECT consumed FROM bursar.allowance_windows")
        assert cur.fetchone() == (Decimal(0),)
        cur.execute("SELECT consumed FROM bursar.quota_windows")
        assert cur.fetchone() == (Decimal(0),)
        cur.execute("SELECT sum(amount) FROM bursar.quota_usage_events WHERE usage_charge_id = %s", (charge,))
        assert cur.fetchone() == (Decimal(0),)
        cur.execute("SELECT balance FROM bursar.credit_accounts WHERE subject_id = %s", (subject,))
        assert cur.fetchone() == (Decimal(10),)
        cur.execute("SELECT allowance_covered, charged FROM bursar.credit_usage_charges WHERE id = %s", (charge,))
        assert cur.fetchone() == (Decimal(3), Decimal(2))


def test_zero_and_record_only(pg_database_url: str) -> None:
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        cur.execute("SELECT charge_id FROM bursar.post_usage(%s, 'completion', 0, 'zero', 'billable')", (subject,))
        charge = cur.fetchone()[0]
        cur.execute(
            "SELECT refunded_amount, allowance_restored, error_code "
            "FROM bursar.reverse_usage_charge(%s, %s, 'reverse')",
            (subject, charge),
        )
        assert cur.fetchone() == (Decimal(0), Decimal(0), None)
        cur.execute("SELECT charge_id FROM bursar.post_usage(%s, 'completion', 5, 'record', 'record_only')", (subject,))
        record = cur.fetchone()[0]
        cur.execute("SELECT error_code FROM bursar.reverse_usage_charge(%s, %s, 'other')", (subject, record))
        assert cur.fetchone() == ("not_billable",)
        cur.execute("SELECT error_code FROM bursar.reverse_usage_charge(%s, %s, 'other')", (str(uuid4()), charge))
        assert cur.fetchone() == ("missing_charge",)


def test_rolling_allowance_only_restores_capacity(pg_database_url: str) -> None:
    config = deepcopy(CONFIG)
    plan = config["plans"]["pro"]
    window = {"type": "rolling", "duration": {"unit": "day", "count": 1}}
    plan["allowed_operations"] = ["completion"]
    plan["credit_allowance"] = {"amount": "3", "priority": 5, "window": window}
    plan["quotas"] = {
        "completion": {
            "operation": "completion",
            "measure": "input_tokens",
            "limit": "2",
            "window": window,
            "enforcement": "block",
        }
    }
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        cur.execute("SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'rolling')", (Json(config),))
        revision = cur.fetchone()[0]
        cur.execute(
            "SELECT id FROM bursar.catalog_plans WHERE catalog_revision_id = %s AND plan_key = 'pro'", (revision,)
        )
        plan_id = cur.fetchone()[0]
        cur.execute("SELECT bursar.assign_plan(%s, %s, now(), NULL)", (subject, plan_id))
        cur.execute(
            "SELECT charge_id, ledger_entry_id, allowance_covered, error_code "
            "FROM bursar.post_usage(%s, 'completion', 3, 'job', 'billable', "
            "p_measures => '{\"input_tokens\": 2}'::jsonb)",
            (subject,),
        )
        charge, ledger, allowance, error = cur.fetchone()
        assert ledger is None and allowance == 3 and error is None
        cur.execute(
            "SELECT refund_entry_id, refunded_amount, allowance_restored, error_code "
            "FROM bursar.reverse_usage_charge(%s, %s, 'reverse')",
            (subject, charge),
        )
        assert cur.fetchone() == (None, Decimal(0), Decimal(3), None)
        cur.execute(
            "SELECT ledger_entry_id, allowance_covered, error_code "
            "FROM bursar.post_usage(%s, 'completion', 3, 'retry-job', 'billable', "
            "p_measures => '{\"input_tokens\": 2}'::jsonb)",
            (subject,),
        )
        assert cur.fetchone() == (None, Decimal(3), None)


def test_simultaneous_reversal_replays_once(pg_database_url: str) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        cur.execute("SELECT charge_id FROM bursar.post_usage(%s, 'completion', 0, 'job', 'billable')", (subject,))
        charge = cur.fetchone()[0]
    barrier = Barrier(2)

    def reverse() -> tuple:
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cur:
            cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
            cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
            cur.execute("SET LOCAL ROLE bursar_client")
            barrier.wait(timeout=10)
            cur.execute("SELECT * FROM bursar.reverse_usage_charge(%s, %s, 'reverse')", (subject, charge))
            return cur.fetchone()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: reverse(), range(2)))
    assert results[0][0] == results[1][0]
    assert {row[4] for row in results} == {False, True}
    assert all(row[5] is None for row in results)


def test_settled_lease_restores_original_window_and_receipts(pg_database_url: str) -> None:
    config = deepcopy(CONFIG)
    plan = config["plans"]["pro"]
    plan["allowed_operations"] = ["completion"]
    plan["credit_allowance"] = {
        "amount": "3",
        "priority": 5,
        "window": {"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"},
    }
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        cur.execute(
            "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'lease-reverse')", (Json(config),)
        )
        revision = cur.fetchone()[0]
        cur.execute(
            "SELECT id FROM bursar.catalog_plans WHERE catalog_revision_id = %s AND plan_key = 'pro'", (revision,)
        )
        cur.execute("SELECT bursar.assign_plan(%s, %s, now(), NULL)", (subject, cur.fetchone()[0]))
        cur.execute(
            "SELECT lease_id, error_code FROM bursar.create_lease_for_operation(%s, 'completion', 2, 'lease')",
            (subject,),
        )
        lease, error = cur.fetchone()
        assert lease and error is None
        cur.execute("SELECT charge_id, error_code FROM bursar.settle_lease(%s, %s, 2, 'settlement')", (subject, lease))
        charge, error = cur.fetchone()
        assert charge and error is None
        cur.execute("SELECT allowance_window_id FROM bursar.credit_usage_charges WHERE id = %s", (charge,))
        assert cur.fetchone()[0] is not None
        cur.execute("SELECT error_code FROM bursar.reverse_usage_charge(%s, %s, 'reverse')", (subject, charge))
        assert cur.fetchone() == (None,)
        cur.execute("SELECT consumed FROM bursar.allowance_windows")
        assert cur.fetchone() == (Decimal(0),)
        for key, kind in (("lease", "lease"), ("settlement", "charge")):
            cur.execute(
                "SELECT status, usage_charge_id FROM bursar.get_operation_receipt(%s, %s, %s)", (subject, key, kind)
            )
            assert cur.fetchone() == ("reversed", charge)

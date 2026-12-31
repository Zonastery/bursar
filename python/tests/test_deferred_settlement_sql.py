"""Deferred settlement is an explicit, tenant-scoped catalog policy."""

from copy import deepcopy
from uuid import uuid4

import psycopg2
import pytest
from psycopg2.extras import Json

from tests.conftest import TEST_TENANT_ID
from tests.test_store_integration import CONFIG

pytestmark = pytest.mark.integration


def _config(enabled: bool) -> dict:
    config = deepcopy(CONFIG)
    config["entitlements"] = {"features": {"assist": {"type": "boolean", "default": False}}}
    config["admission"] = {"policies": {"policy": {}}}
    if enabled:
        config["admission"]["policies"]["policy"]["deferred_settlement"] = {"completion": "assist"}
    config["plans"]["pro"].update(
        {
            "admission_policy": "policy",
            "features": {"assist": True},
            "allowed_operations": ["completion"],
            "credit_allowance": {
                "amount": "3",
                "priority": 5,
                "window": {
                    "type": "calendar",
                    "unit": "month",
                    "count": 1,
                    "timezone": "UTC",
                },
            },
        }
    )
    return config


def _publish(cur, config, subject):
    cur.execute("SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'deferred-test')", (Json(config),))
    revision = cur.fetchone()[0]
    cur.execute("SELECT id FROM bursar.catalog_plans WHERE catalog_revision_id = %s AND plan_key = 'pro'", (revision,))
    cur.execute("SELECT bursar.assign_plan(%s, %s, now(), NULL)", (subject, cur.fetchone()[0]))


def _lease(cur, subject, key, feature="assist"):
    cur.execute(
        "SELECT lease_id, error_code, minimum_balance, reserved_amount "
        "FROM bursar.create_lease_for_operation(%s, 'completion', 0, %s, p_feature => %s)",
        (subject, key, feature),
    )
    return cur.fetchone()


def test_opt_in_overrun_replay_and_paid_debt_guard(pg_database_url):
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        _publish(cur, _config(True), subject)
        cur.execute("SET LOCAL ROLE bursar_client")
        cur.execute("SELECT deferred_settlement FROM bursar.get_subject_plan(%s)", (subject,))
        assert cur.fetchone() == ({"completion": "assist"},)
        lease, error, floor, reserved = _lease(cur, subject, "lease")
        assert lease and error is None and floor == 0 and reserved == 0, error
        assert _lease(cur, subject, "lease")[0] == lease
        cur.execute("SELECT charge_id, error_code FROM bursar.settle_lease(%s, %s, 5, 'settlement')", (subject, lease))
        charge, error = cur.fetchone()
        assert charge and error is None
        cur.execute(
            "SELECT charge_id, replayed, error_code FROM bursar.settle_lease(%s, %s, 5, 'settlement')", (subject, lease)
        )
        assert cur.fetchone() == (charge, True, None)
        assert _lease(cur, subject, "next")[1] == "insufficient_headroom"
        cur.execute("SELECT error_code FROM bursar.post_usage(%s, 'completion', 1, 'paid', 'billable')", (subject,))
        assert cur.fetchone() == ("insufficient_credits",)
        cur.execute("SELECT error_code FROM bursar.post_usage(%s, 'completion', 0, 'free', 'billable')", (subject,))
        assert cur.fetchone() == (None,)


def test_default_and_unmatched_feature_keep_ordinary_floor(pg_database_url):
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        _publish(cur, _config(False), subject)
        lease, error, floor, reserved = _lease(cur, subject, "ordinary")
        assert lease and error is None and floor == 0 and reserved == 0, error
        cur.execute("SELECT error_code FROM bursar.settle_lease(%s, %s, 5, 'settle')", (subject, lease))
        assert cur.fetchone()[0] is not None


def test_policy_change_does_not_change_lease_replay_or_settlement(pg_database_url):
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        _publish(cur, _config(True), subject)
        lease, error, _, _ = _lease(cur, subject, "lease")
        assert lease and error is None
        conn.commit()
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        cur.execute(
            "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'new-policy')", (Json(_config(False)),)
        )
        assert cur.fetchone()[0]
        assert _lease(cur, subject, "lease")[0] == lease
        cur.execute("SELECT error_code FROM bursar.settle_lease(%s, %s, 5, 'settle')", (subject, lease))
        assert cur.fetchone() == (None,)


def test_debt_guard_survives_plan_change_without_deferred_policy(pg_database_url):
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        _publish(cur, _config(True), subject)
        lease, error, _, _ = _lease(cur, subject, "deferred")
        assert lease and error is None
        cur.execute("SELECT error_code FROM bursar.settle_lease(%s, %s, 5, 'settle')", (subject, lease))
        assert cur.fetchone() == (None,)
        conn.commit()
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        _publish(cur, _config(False), subject)
        cur.execute("SELECT error_code FROM bursar.post_usage(%s, 'completion', 2, 'fixed', 'billable')", (subject,))
        assert cur.fetchone() == ("insufficient_credits",)


def test_deferred_and_fixed_reservations_cannot_compete(pg_database_url):
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        _publish(cur, _config(True), subject)
        cur.execute("SELECT error_code FROM bursar.post_credit(%s, 'grant', 10, 'seed', 'seed')", (subject,))
        assert cur.fetchone() == (None,)
        lease, error, _, _ = _lease(cur, subject, "deferred")
        assert lease and error is None
        cur.execute(
            "SELECT error_code FROM bursar.create_lease_for_operation(%s, 'completion', 5, 'fixed')", (subject,)
        )
        assert cur.fetchone() == ("max_concurrent_reached",)
        # An unmatched zero-estimate lease keeps ordinary prepaid settlement.
        _, error, floor, _ = _lease(cur, subject, "missing-feature", None)
        assert error is None and floor == 0

        other = str(uuid4())
        cur.execute(
            "SELECT plan_id FROM bursar.account_plan_assignments WHERE account_id = bursar.account_for_subject(%s)",
            (subject,),
        )
        cur.execute("SELECT bursar.assign_plan(%s, %s, now(), NULL)", (other, cur.fetchone()[0]))
        cur.execute("SELECT error_code FROM bursar.post_credit(%s, 'grant', 10, 'seed', 'seed')", (other,))
        assert cur.fetchone() == (None,)
        cur.execute("SELECT error_code FROM bursar.create_lease_for_operation(%s, 'completion', 5, 'fixed')", (other,))
        assert cur.fetchone() == (None,)
        assert _lease(cur, other, "deferred")[1] == "max_concurrent_reached"


@pytest.mark.parametrize("mapping", [{"missing": "assist"}, {"completion": "missing"}])
def test_catalog_rejects_unknown_deferred_references(pg_database_url, mapping):
    config = _config(True)
    config["admission"]["policies"]["policy"]["deferred_settlement"] = mapping
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        with pytest.raises(psycopg2.Error):
            cur.execute(
                "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'invalid')", (Json(config),)
            )


def test_disabled_feature_is_not_entitled(pg_database_url):
    subject = str(uuid4())
    config = _config(True)
    config["plans"]["pro"]["features"]["assist"] = False
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        _publish(cur, config, subject)
        assert _lease(cur, subject, "disabled")[1] == "feature_not_entitled"


def test_explicit_null_mapping_uses_default_policy(pg_database_url):
    subject = str(uuid4())
    config = _config(False)
    config["admission"]["policies"]["policy"]["deferred_settlement"] = None
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        _publish(cur, config, subject)
        _, error, floor, _ = _lease(cur, subject, "ordinary")
        assert error is None and floor == 0

"""Account-period allowance and quota continuity against PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import psycopg2
import pytest
from psycopg2.extras import Json

from bursar.config import canonical_bursar_config_dict
from tests.conftest import TEST_TENANT_ID
from tests.test_billing_integration import PRICING_DICT

pytestmark = pytest.mark.integration


def _catalog(window=None):
    config = deepcopy(PRICING_DICT)
    window = window or {"type": "plan_assignment", "interval": {"unit": "day", "count": 30}, "timezone": "UTC"}
    for key, amount in (("free", "0"), ("pro", "100"), ("enterprise", "200")):
        config["plans"][key]["credit_allowance"] = {"amount": amount, "priority": 5, "window": window}
        config["plans"][key]["evolution"] = {"default_rollout": "immediate"}
        config["plans"][key]["allowed_operations"] = ["inference"]
    return config


def _setup(cur, config, start):
    subject = str(uuid4())
    cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
    cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
    cur.execute(
        "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'windows')",
        (Json(canonical_bursar_config_dict(config)),),
    )
    revision = cur.fetchone()[0]
    cur.execute("SELECT plan_key, id FROM bursar.catalog_plans WHERE catalog_revision_id = %s", (revision,))
    plans = dict(cur.fetchall())
    cur.execute("SELECT bursar.account_for_subject(%s)", (subject,))
    account = cur.fetchone()[0]
    cur.execute(
        "SELECT id FROM bursar.catalog_offers WHERE catalog_revision_id = %s AND offer_key = 'pro_monthly'", (revision,)
    )
    offer = cur.fetchone()[0]
    cur.execute(
        "INSERT INTO bursar.billing_subscriptions(subject_id, provider, provider_environment, "
        "provider_subscription_id, offer_id, catalog_revision_id, status, provider_updated_at, status_changed_at) "
        "VALUES (%s, 'stripe', 'test', %s, %s, %s, 'active', now(), now()) RETURNING id",
        (subject, str(uuid4()), offer, revision),
    )
    subscription = cur.fetchone()[0]
    _assign(cur, subject, plans["pro"], start, subscription)
    return subject, account, subscription, plans


def _assign(cur, subject, plan, start, subscription):
    cur.execute("SELECT bursar.assign_plan(%s, %s, %s, %s)", (subject, plan, start, subscription))
    assert cur.fetchone() == (True,)


def _allowance(cur, subject):
    cur.execute("SELECT allowance_total, allowance_remaining FROM bursar.get_subject_allowance(%s)", (subject,))
    row = cur.fetchone()
    assert row is not None
    return row


def _charge(cur, subject, amount, key="usage", tokens=1):
    cur.execute(
        "SELECT allowance_covered, error_code FROM bursar.post_usage(%s, 'inference', %s, %s, 'billable', "
        "p_measures => %s)",
        (subject, amount, key, Json({"tokens": tokens})),
    )
    return cur.fetchone()


@pytest.mark.parametrize(("elapsed", "share"), [(0, 30), (15, 15), (29, 1)])
@pytest.mark.parametrize("missing_window", [False, True])
def test_subscription_proration_and_repeated_changes(pg_database_url, elapsed, share, missing_window):
    start = datetime.now(UTC) - timedelta(days=elapsed, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, subscription, plans = _setup(cur, _catalog(), start)
        if missing_window:
            cur.execute("DELETE FROM bursar.allowance_windows WHERE account_id = %s", (account,))
        else:
            assert _charge(cur, subject, 40) == (40, None)
        _assign(cur, subject, plans["enterprise"], datetime.now(UTC), subscription)
        old_share = (Decimal(100) * share / 30).quantize(Decimal("0.000001"))
        new_share = (Decimal(200) * share / 30).quantize(Decimal("0.000001"))
        total = Decimal(100) + new_share - old_share
        assert _allowance(cur, subject) == (total, total - (0 if missing_window else 40))
        _assign(cur, subject, plans["pro"], datetime.now(UTC), subscription)
        _assign(cur, subject, plans["enterprise"], datetime.now(UTC), subscription)
        assert _allowance(cur, subject)[0] == total
        cur.execute("SELECT starts_at FROM bursar.account_plan_assignments WHERE account_id = %s", (account,))
        assert cur.fetchone() == (start,)


def test_lapse_recovery_and_different_subscription_anchor(pg_database_url):
    start = datetime.now(UTC) - timedelta(days=15, minutes=2)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, subscription, plans = _setup(cur, _catalog(), start)
        assert _charge(cur, subject, 40) == (40, None)
        cur.execute("SELECT bursar.unassign_plan(%s)", (subject,))
        assert cur.fetchone() == (True,)
        _assign(cur, subject, plans["pro"], datetime.now(UTC), subscription)
        assert _allowance(cur, subject) == (100, 60)
        cur.execute("SELECT starts_at FROM bursar.account_plan_assignments WHERE account_id = %s", (account,))
        assert cur.fetchone() == (start,)
        cur.execute(
            "SELECT offer_id, catalog_revision_id FROM bursar.billing_subscriptions WHERE id = %s", (subscription,)
        )
        row = cur.fetchone()
        assert row is not None
        offer, revision = row
        cur.execute(
            "INSERT INTO bursar.billing_subscriptions(subject_id, provider, provider_environment, "
            "provider_subscription_id, offer_id, catalog_revision_id, status, provider_updated_at, status_changed_at) "
            "VALUES (%s, 'stripe', 'test', %s, %s, %s, 'active', now(), now()) RETURNING id",
            (subject, str(uuid4()), offer, revision),
        )
        row = cur.fetchone()
        assert row is not None
        other = row[0]
        new_start = datetime.now(UTC) - timedelta(days=1)
        _assign(cur, subject, plans["pro"], new_start, other)
        assert _allowance(cur, subject) == (100, 100)
        cur.execute("SELECT starts_at FROM bursar.account_plan_assignments WHERE account_id = %s", (account,))
        assert cur.fetchone() == (new_start,)


def test_downgrade_over_consumption_and_next_period(pg_database_url):
    start = datetime.now(UTC) - timedelta(days=29, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, subscription, plans = _setup(cur, _catalog(), start)
        _assign(cur, subject, plans["enterprise"], start, subscription)
        assert _charge(cur, subject, Decimal("103")) == (Decimal("103"), None)
        _assign(cur, subject, plans["pro"], start, subscription)
        assert _allowance(cur, subject) == (100, 0)
        # Move the anchor across the boundary to simulate the next renewal.
        cur.execute(
            "UPDATE bursar.account_plan_assignments SET starts_at = starts_at - interval '1 day' WHERE account_id = %s",
            (account,),
        )
        assert _allowance(cur, subject) == (100, 100)


def test_hold_settles_against_changed_allowance(pg_database_url):
    start = datetime.now(UTC) - timedelta(days=15, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, _, subscription, plans = _setup(cur, _catalog(), start)
        cur.execute(
            "SELECT lease_id, error_code FROM bursar.create_lease_for_operation(%s, 'inference', 40, 'hold')",
            (subject,),
        )
        row = cur.fetchone()
        assert row is not None
        lease, error = row
        assert lease is not None and error is None
        _assign(cur, subject, plans["enterprise"], start, subscription)
        assert _allowance(cur, subject) == (150, 110)
        cur.execute(
            "SELECT allowance_covered, error_code FROM bursar.settle_lease(%s, %s, 40, 'settle')", (subject, lease)
        )
        assert cur.fetchone() == (40, None)
        assert _allowance(cur, subject) == (150, 110)


@pytest.mark.parametrize("calendar", [False, True])
def test_free_subscription_and_new_subscription_window_identity(pg_database_url, calendar):
    window = {"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"} if calendar else None
    config = _catalog(window)
    config["plans"]["free"]["credit_allowance"]["amount"] = "20"
    start = datetime.now(UTC) - timedelta(days=5, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, subscription, plans = _setup(cur, config, start)
        cur.execute("SELECT bursar.unassign_plan(%s)", (subject,))
        cur.execute("SELECT bursar.assign_plan(%s, %s, %s)", (subject, plans["free"], start - timedelta(days=10)))
        assert _charge(cur, subject, 10) == (10, None)
        _assign(cur, subject, plans["pro"], start, subscription)
        assert _allowance(cur, subject) == ((100, 90) if calendar else (100, 100))
        cur.execute("SELECT bursar.unassign_plan(%s)", (subject,))
        cur.execute("SELECT bursar.assign_plan(%s, %s, %s)", (subject, plans["free"], start - timedelta(days=10)))
        assert _allowance(cur, subject) == ((20, 10) if calendar else (20, 10))
        cur.execute("SELECT count(*) FROM bursar.allowance_windows WHERE account_id = %s", (account,))
        assert cur.fetchone() == ((1 if calendar else 2),)


def test_allowance_added_removed_and_changed_window(pg_database_url):
    config = _catalog()
    del config["plans"]["pro"]["credit_allowance"]
    config["plans"]["enterprise"]["credit_allowance"]["window"] = {
        "type": "plan_assignment",
        "interval": {"unit": "week", "count": 1},
        "timezone": "UTC",
    }
    start = datetime.now(UTC) - timedelta(days=15, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, _, subscription, plans = _setup(cur, config, start)
        assert _allowance_or_none(cur, subject) is None
        _assign(cur, subject, plans["enterprise"], start, subscription)
        assert _allowance(cur, subject) == (Decimal("171.428571"), Decimal("171.428571"))
        _assign(cur, subject, plans["pro"], start, subscription)
        assert _allowance_or_none(cur, subject) is None


def test_subday_window_replaces_full_allowance(pg_database_url):
    window = {"type": "rolling", "duration": {"unit": "hour", "count": 1}}
    start = datetime.now(UTC) - timedelta(minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, _, subscription, plans = _setup(cur, _catalog(window), start)
        assert _charge(cur, subject, 40) == (40, None)
        _assign(cur, subject, plans["enterprise"], start, subscription)
        assert _allowance(cur, subject) == (200, 160)


@pytest.mark.parametrize("dst_delta", [-3600, 3600])
def test_first_day_with_daylight_saving_transition_is_full(pg_database_url, dst_delta):
    start = datetime.now(UTC) - timedelta(minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        # Pick an upcoming transition in either hemisphere so this stays independent of the test date.
        cur.execute(
            """
            SELECT zones.timezone, counts.count
            FROM (VALUES ('America/New_York'), ('Australia/Sydney')) AS zones(timezone)
            CROSS JOIN generate_series(1, 11) AS counts(count)
            CROSS JOIN LATERAL bursar.policy_period_window(
                %s, 'month', counts.count, 'plan_assignment', zones.timezone, statement_timestamp()
            ) AS period
            WHERE extract(epoch FROM (period.window_end - period.window_start))
                - extract(epoch FROM ((period.window_end AT TIME ZONE zones.timezone)
                                      - (period.window_start AT TIME ZONE zones.timezone))) = %s
            ORDER BY counts.count LIMIT 1
            """,
            (start, dst_delta),
        )
        row = cur.fetchone()
        assert row is not None
        timezone, count = row
        window = {"type": "plan_assignment", "interval": {"unit": "month", "count": count}, "timezone": timezone}
        subject, _, subscription, plans = _setup(cur, _catalog(window), start)
        _assign(cur, subject, plans["enterprise"], start, subscription)
        assert _allowance(cur, subject) == (200, 200)


def _allowance_or_none(cur, subject):
    cur.execute("SELECT allowance_total, allowance_remaining FROM bursar.get_subject_allowance(%s)", (subject,))
    return cur.fetchone()


@pytest.mark.parametrize("change", ["raise", "lower", "remove", "add"])
def test_revision_changes_before_first_use_in_period(pg_database_url, change):
    config = _catalog()
    allowance = config["plans"]["pro"]["credit_allowance"]
    if change == "add":
        del config["plans"]["pro"]["credit_allowance"]
    start = datetime.now(UTC) - timedelta(days=5, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, _, _ = _setup(cur, config, start)
        cur.execute("DELETE FROM bursar.allowance_windows WHERE account_id = %s", (account,))
        if change == "remove":
            del config["plans"]["pro"]["credit_allowance"]
        elif change == "add":
            config["plans"]["pro"]["credit_allowance"] = allowance
        else:
            allowance["amount"] = "150" if change == "raise" else "50"
        cur.execute(
            "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, %s)",
            (Json(canonical_bursar_config_dict(config)), change),
        )
        assert cur.fetchone() is not None
        if change == "remove":
            assert _allowance_or_none(cur, subject) is None
            cur.execute(
                "SELECT allowance, consumed, reserved FROM bursar.allowance_windows WHERE account_id = %s", (account,)
            )
            assert cur.fetchone() == (0, 0, 0)
        else:
            expected = {"raise": 150, "lower": 50, "add": 100}[change]
            assert _allowance(cur, subject) == (expected, expected)


def test_calendar_free_to_subscription_before_first_use(pg_database_url):
    config = _catalog({"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"})
    config["plans"]["free"]["credit_allowance"]["amount"] = "20"
    start = datetime.now(UTC) - timedelta(days=5, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, subscription, plans = _setup(cur, config, start)
        cur.execute("SELECT bursar.assign_plan(%s, %s, %s)", (subject, plans["free"], start))
        assert cur.fetchone() == (True,)
        cur.execute("DELETE FROM bursar.allowance_windows WHERE account_id = %s", (account,))
        _assign(cur, subject, plans["pro"], start, subscription)
        assert _allowance(cur, subject) == (100, 100)


def test_manual_plan_change_before_first_use(pg_database_url):
    config = _catalog({"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"})
    start = datetime.now(UTC) - timedelta(days=5, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, _, plans = _setup(cur, config, start)
        cur.execute("SELECT bursar.assign_plan(%s, %s, %s)", (subject, plans["pro"], start))
        assert cur.fetchone() == (True,)
        cur.execute("DELETE FROM bursar.allowance_windows WHERE account_id = %s", (account,))
        cur.execute("SELECT bursar.assign_plan(%s, %s, %s)", (subject, plans["enterprise"], start))
        assert cur.fetchone() == (True,)
        assert _allowance(cur, subject) == (200, 200)


def test_lapse_and_recovery_before_first_use(pg_database_url):
    start = datetime.now(UTC) - timedelta(days=5, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, subscription, plans = _setup(cur, _catalog(), start)
        cur.execute("DELETE FROM bursar.allowance_windows WHERE account_id = %s", (account,))
        cur.execute("SELECT bursar.unassign_plan(%s)", (subject,))
        assert cur.fetchone() == (True,)
        cur.execute("SELECT allowance FROM bursar.allowance_windows WHERE account_id = %s", (account,))
        assert cur.fetchone() == (0,)
        _assign(cur, subject, plans["pro"], start, subscription)
        assert _allowance(cur, subject) == (100, 100)


def test_active_subscription_does_not_move_anchor_before_trial_end(pg_database_url):
    start = datetime.now(UTC) - timedelta(days=5, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, subscription, _ = _setup(cur, _catalog(), start)
        assert _charge(cur, subject, 40) == (40, None)
        cur.execute(
            "UPDATE bursar.billing_subscriptions SET trial_end = now() + interval '1 day' "
            "WHERE id = %s RETURNING provider_updated_at",
            (subscription,),
        )
        row = cur.fetchone()
        assert row is not None
        updated_at = row[0]
        cur.execute(
            "INSERT INTO bursar.billing_events(subject_id, provider, provider_environment, provider_event_id, "
            "event_type, status, completed_at) VALUES (%s, 'stripe', 'test', 'future-trial', "
            "'subscription.updated', 'completed', now()) RETURNING id",
            (subject,),
        )
        row = cur.fetchone()
        assert row is not None
        cur.execute(
            "SELECT bursar.reconcile_subscription_entitlement(%s, %s, %s, 'active', %s, %s, true, 'test')",
            (subject, subscription, row[0], updated_at, start),
        )
        assert cur.fetchone() == ("applied",)
        assert _allowance(cur, subject) == (100, 60)
        cur.execute("SELECT starts_at FROM bursar.account_plan_assignments WHERE account_id = %s", (account,))
        assert cur.fetchone() == (start,)


@pytest.mark.parametrize("strategy", ["immediate", "next_renewal"])
def test_revision_allowance_changes_on_prorated_window(pg_database_url, strategy):
    config = _catalog()
    config["plans"]["enterprise"]["evolution"]["default_rollout"] = strategy
    start = datetime.now(UTC) - timedelta(days=15, minutes=5)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, subscription, plans = _setup(cur, config, start)
        assert _charge(cur, subject, 40) == (40, None)
        _assign(cur, subject, plans["enterprise"], start, subscription)
        assert _allowance(cur, subject) == (150, 110)
        cur.execute(
            "UPDATE bursar.billing_subscriptions SET current_period_end = now() + interval '1 day' WHERE id = %s",
            (subscription,),
        )

        def publish(label):
            cur.execute(
                "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, %s)",
                (Json(canonical_bursar_config_dict(config)), label),
            )
            assert cur.fetchone() is not None
            if strategy == "next_renewal":
                cur.execute(
                    "UPDATE bursar.plan_assignment_changes SET effective_at = now() - interval '1 second' "
                    "WHERE account_id = %s AND state = 'scheduled'",
                    (account,),
                )
                cur.execute("SELECT bursar.apply_due_plan_assignment_changes(10)")
                assert cur.fetchone() == (1,)

        plan = config["plans"]["enterprise"]
        allowance = plan["credit_allowance"]
        allowance["amount"] = "250"
        publish("raise")
        assert _allowance(cur, subject) == (200, 160)
        allowance["amount"] = "130"
        publish("lower")
        assert _allowance(cur, subject) == (80, 40)
        del plan["credit_allowance"]
        publish("remove")
        assert _allowance_or_none(cur, subject) is None
        allowance["amount"] = "300"
        plan["credit_allowance"] = allowance
        publish("add")
        assert _allowance(cur, subject) == (300, 260)
        allowance["window"] = {"type": "plan_assignment", "interval": {"unit": "week", "count": 1}, "timezone": "UTC"}
        publish("different-period")
        assert _allowance(cur, subject) == (300, 300)


@pytest.mark.parametrize("rolling", [False, True])
def test_quota_and_allowance_survive_plan_change_and_rollout(pg_database_url, rolling):
    window = (
        {"type": "rolling", "duration": {"unit": "day", "count": 30}}
        if rolling
        else {"type": "plan_assignment", "interval": {"unit": "day", "count": 30}, "timezone": "UTC"}
    )
    config = _catalog(window)
    for key, limit in (("pro", "10"), ("enterprise", "20")):
        config["plans"][key]["quotas"] = {
            "requests": {
                "operation": "inference",
                "measure": "tokens",
                "limit": limit,
                "window": window,
                "enforcement": "block",
            }
        }
    start = datetime.now(UTC) - timedelta(days=15, minutes=2)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, _, subscription, plans = _setup(cur, config, start)
        assert _charge(cur, subject, 40, tokens=7) == (40, None)
        _assign(cur, subject, plans["enterprise"], datetime.now(UTC), subscription)
        cur.execute("SELECT consumed, quota_limit FROM bursar.get_subject_quota_state(%s)", (subject,))
        assert cur.fetchone() == (7, 20)
        assert _allowance(cur, subject) == ((200, 160) if rolling else (150, 110))
        config["plans"]["enterprise"]["quotas"]["requests"]["limit"] = "6"
        config["plans"]["enterprise"]["credit_allowance"]["amount"] = "250"
        cur.execute(
            "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'windows-next')",
            (Json(canonical_bursar_config_dict(config)),),
        )
        cur.fetchone()
        cur.execute("SELECT consumed, quota_limit, remaining FROM bursar.get_subject_quota_state(%s)", (subject,))
        assert cur.fetchone() == (7, 6, 0)
        assert _charge(cur, subject, 1, key="blocked") == (0, "quota_exceeded")
        assert _allowance(cur, subject) == ((250, 210) if rolling else (200, 160))
        cur.execute("SET LOCAL ROLE bursar_client")
        assert _allowance(cur, subject) == ((250, 210) if rolling else (200, 160))
        cur.execute("RESET ROLE")
        quotas = config["plans"]["enterprise"]["quotas"]
        quotas["renamed"] = quotas.pop("requests")
        cur.execute(
            "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, 'rename-quota')",
            (Json(canonical_bursar_config_dict(config)),),
        )
        cur.fetchone()
        cur.execute("SELECT quota_key, consumed FROM bursar.get_subject_quota_state(%s)", (subject,))
        assert cur.fetchone() == ("renamed", 0)
        _assign(cur, subject, plans["pro"], start, subscription)
        cur.execute("SELECT quota_key, consumed, quota_limit FROM bursar.get_subject_quota_state(%s)", (subject,))
        assert cur.fetchone() == ("requests", 7, 10)


@pytest.mark.concurrency
@pytest.mark.parametrize("missing_window", [False, True])
def test_charge_and_assignment_serialize(pg_database_url, missing_window):
    start = datetime.now(UTC) - timedelta(days=15, minutes=2)
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        subject, account, subscription, plans = _setup(cur, _catalog(), start)
        if missing_window:
            cur.execute("DELETE FROM bursar.allowance_windows WHERE account_id = %s", (account,))
    barrier = Barrier(2)

    def run(change):
        with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
            cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
            barrier.wait(timeout=10)
            if change:
                _assign(cur, subject, plans["enterprise"], datetime.now(UTC), subscription)
            else:
                assert _charge(cur, subject, 40) == (40, None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run, (False, True)))
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        assert _allowance(cur, subject) == (150, 110)

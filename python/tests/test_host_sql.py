"""Host-owned transactional SQL entry points against PostgreSQL."""

from copy import deepcopy
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql

from bursar import ConcurrencyLimitError
from bursar.credits.service import CreditsService
from tests.conftest import TEST_TENANT_ID, TEST_TENANT_SLUG
from tests.test_lease_lifecycle import _reserve, _service
from tests.test_store_integration import CONFIG

pytestmark = [pytest.mark.integration, pytest.mark.security]


def _call(cursor, function, subject, key, tenant=TEST_TENANT_SLUG):
    cursor.execute(
        sql.SQL("SELECT bursar.{}(%s, %s, %s)").format(sql.Identifier(function)),
        (tenant, subject, key),
    )
    return cursor.fetchone()[0]


def _expire(connection, lease_id, *, sweep=False):
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE bursar.credit_leases SET created_at = now() - interval '2 minutes', "
            "expires_at = now() - interval '1 minute' WHERE id = %s",
            (lease_id,),
        )
        if sweep:
            cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
            cursor.execute("SELECT bursar.expire_leases()")
    connection.commit()


def test_host_completion_commits_or_rolls_back_with_charge(pg_store, pg_database_url):
    service = _service(pg_store)
    subject = str(uuid4())
    service.add_credits(subject, 10, idempotency_key="seed")
    service.hold_job(subject, "job", job_key="commit")
    service.hold_job(subject, "job", job_key="rollback")
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE host_jobs (job_key text PRIMARY KEY, subject_id uuid, status text)")
        cur.execute(
            """
            CREATE FUNCTION pg_temp.complete_job(p_key text) RETURNS void LANGUAGE plpgsql AS $$
            DECLARE v_job host_jobs%ROWTYPE;
            BEGIN
                SELECT * INTO STRICT v_job FROM host_jobs WHERE job_key = p_key FOR UPDATE;
                UPDATE host_jobs SET status = 'done' WHERE job_key = p_key;
                PERFORM bursar.settle_job('bursar-tests', v_job.subject_id, v_job.job_key);
            END $$
            """
        )
        cur.execute(
            "INSERT INTO host_jobs VALUES ('commit', %s, 'pending'), ('rollback', %s, 'pending')", (subject, subject)
        )
        conn.commit()
        cur.execute("SELECT pg_temp.complete_job('commit')")
        cur.execute("SELECT pg_temp.complete_job('commit')")
        conn.commit()
        assert service.get_balance(subject).balance == 8
        cur.execute("SELECT pg_temp.complete_job('rollback')")
        conn.rollback()
        cur.execute("SELECT job_key, status FROM host_jobs ORDER BY job_key")
        assert cur.fetchall() == [("commit", "done"), ("rollback", "pending")]
        assert service.get_balance(subject).balance == 8
        cur.execute("SELECT status FROM bursar.credit_leases WHERE idempotency_key = 'rollback'")
        assert cur.fetchone() == ("active",)


def test_host_and_sdk_settlements_are_interoperable(pg_store, pg_database_url):
    service = _service(pg_store)
    subject = str(uuid4())
    service.add_credits(subject, 20, idempotency_key="seed")
    for key in ("sql-first", "sdk-first", "different-amount"):
        service.hold_job(subject, "job", job_key=key)

    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        _call(cur, "settle_job", subject, "sql-first")
    assert service.settle_job(subject, "sql-first").idempotent
    assert service.settle_job(subject, "sdk-first").amount == 2
    assert service.settle_job(subject, "different-amount", 3).amount == 3
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        _call(cur, "settle_job", subject, "sdk-first")
        _call(cur, "settle_job", subject, "different-amount")
    assert service.get_balance(subject).balance == 13


@pytest.mark.parametrize("sweep", [False, True])
def test_settle_after_expiry_charges(pg_store, pg_database_url, sweep):
    service = _service(pg_store)
    subject = str(uuid4())
    service.add_credits(subject, 10, idempotency_key="seed")
    lease = service.hold_job(subject, "job", job_key="expired")
    with psycopg2.connect(pg_database_url) as conn:
        _expire(conn, lease.lease_id, sweep=sweep)
        with conn.cursor() as cur:
            _call(cur, "settle_job", subject, "expired")
    assert service.get_balance(subject).balance == 8
    assert service.settle_job(subject, "expired").idempotent


@pytest.mark.parametrize("key,error", [("released", "released_lease"), ("missing", "missing_lease")])
def test_settlement_failure_rolls_back_host_update(pg_store, pg_database_url, key, error):
    service = _service(pg_store)
    subject = str(uuid4())
    service.add_credits(subject, 10, idempotency_key="seed")
    service.hold_job(subject, "job", job_key="released")
    service.release_job(subject, "released")
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE host_job (status text)")
        cur.execute("INSERT INTO host_job VALUES ('pending')")
        cur.execute(
            """
            CREATE FUNCTION pg_temp.complete_failing_job(p_subject uuid, p_key text) RETURNS void
            LANGUAGE plpgsql AS $$
            BEGIN
                UPDATE host_job SET status = 'done';
                PERFORM bursar.settle_job('bursar-tests', p_subject, p_key);
            END $$
            """
        )
        conn.commit()
        cur.execute("SAVEPOINT before_completion")
        with pytest.raises(psycopg2.errors.ObjectNotInPrerequisiteState, match=error):
            cur.execute("SELECT pg_temp.complete_failing_job(%s, %s)", (subject, key))
        cur.execute("ROLLBACK TO SAVEPOINT before_completion")
        cur.execute("SELECT status FROM host_job")
        assert cur.fetchone() == ("pending",)
        assert service.get_balance(subject).balance == 10


def test_settlement_propagates_lease_error(pg_store, pg_database_url):
    service = _service(pg_store)
    subject = str(uuid4())
    service.add_credits(subject, 10, idempotency_key="seed")
    _reserve(service, subject, "unknown-cost")
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        with pytest.raises(psycopg2.errors.ObjectNotInPrerequisiteState, match="invalid_request"):
            _call(cur, "settle_job", subject, "unknown-cost")
    assert service.get_balance(subject).balance == 10


def test_settlement_uses_host_usage_backend_context(pg_store, pg_database_url):
    service = _service(pg_store)
    subject = str(uuid4())
    service.add_credits(subject, 10, idempotency_key="seed")
    service.hold_job(subject, "job", job_key="clickhouse")
    service.hold_job(subject, "job", job_key="clickhouse-with-context")
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL ROLE bursar_operator")
        cur.execute("SELECT bursar.begin_usage_backend_cutover(%s, 'clickhouse', now())", (TEST_TENANT_ID,))
        cur.execute("SELECT bursar.finish_usage_backend_cutover(%s, 'clickhouse', 0)", (TEST_TENANT_ID,))
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT nullif(current_setting('bursar.usage_backend', true), '')")
        assert cur.fetchone() == (None,)
        _call(cur, "settle_job", subject, "clickhouse")
        cur.execute("SELECT nullif(current_setting('bursar.usage_backend', true), '')")
        assert cur.fetchone() == (None,)
        cur.execute("SELECT set_config('bursar.usage_backend', 'postgres', true)")
        _call(cur, "settle_job", subject, "clickhouse-with-context")
        cur.execute("SELECT current_setting('bursar.usage_backend')")
        assert cur.fetchone() == ("postgres",)
    assert service.get_balance(subject).balance == 6


def test_release_frees_credit_quota_allowance_and_concurrency(pg_store, pg_database_url):
    config = deepcopy(CONFIG)
    config["pricing"]["operations"]["job"] = {"charge": 2}
    plan = config["plans"]["pro"]
    plan["allowed_operations"] = ["job"]
    plan["concurrency"] = {"max_in_flight": 1}
    window = {"type": "plan_assignment", "interval": {"unit": "month", "count": 1}, "timezone": "UTC"}
    plan["credit_allowance"] = {"amount": "1", "priority": 5, "window": window}
    plan["quotas"] = {
        "jobs": {"operation": "job", "measure": "jobs", "limit": "2", "window": window, "enforcement": "block"}
    }
    service = CreditsService(pg_store)
    service.catalog.publish_and_activate(config)
    subject = str(uuid4())
    service.set_user_plan(subject, "pro")
    service.add_credits(subject, 5, idempotency_key="seed")
    lease = service.hold_job(subject, "job", job_key="one")
    assert pg_store.get_available(subject).reserved == 1
    assert service.get_quota_state(subject)[0].reserved == 1
    with pytest.raises(ConcurrencyLimitError):
        service.hold_job(subject, "job", job_key="blocked")
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        assert _call(cur, "release_job", subject, "one") == "released"
        assert _call(cur, "release_job", subject, "one") == "released"
        assert _call(cur, "release_job", subject, "missing") is None
    assert pg_store.get_available(subject).reserved == 0
    assert service.get_quota_state(subject)[0].reserved == 0
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT reserved FROM bursar.allowance_windows WHERE id = "
            "(SELECT allowance_window_id FROM bursar.credit_leases WHERE id = %s)",
            (lease.lease_id,),
        )
        assert cur.fetchone() == (0,)
    second = service.hold_job(subject, "job", job_key="second")
    with psycopg2.connect(pg_database_url) as conn:
        _expire(conn, second.lease_id)
        with conn.cursor() as cur:
            assert _call(cur, "release_job", subject, "second") == "released"
            assert _call(cur, "release_job", subject, "second") == "released"
    assert service.get_quota_state(subject)[0].reserved == 0
    third = service.hold_job(subject, "job", job_key="third")
    with psycopg2.connect(pg_database_url) as conn:
        _expire(conn, third.lease_id, sweep=True)
        with conn.cursor() as cur:
            assert _call(cur, "release_job", subject, "third") == "expired"
            assert _call(cur, "release_job", subject, "third") == "expired"
    service.hold_job(subject, "job", job_key="fourth")
    service.settle_job(subject, "fourth")
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        assert _call(cur, "release_job", subject, "fourth") == "settled"


def test_host_feature_values_and_missing_account(pg_store, pg_database_url):
    config = deepcopy(CONFIG)
    config["entitlements"] = {
        "features": {
            "chat": {"type": "boolean", "default": False},
            "seats": {"type": "integer", "default": 1},
            "fallback": {"type": "boolean", "default": True},
        }
    }
    config["plans"]["pro"]["features"] = {"chat": True, "seats": 7}
    service = CreditsService(pg_store)
    service.catalog.publish_and_activate(config)
    subject = str(uuid4())
    service.set_user_plan(subject, "pro")
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        assert _call(cur, "get_subject_feature", subject, "chat") is True
        assert _call(cur, "get_subject_feature", subject, "seats") == 7
        assert _call(cur, "get_subject_feature", subject, "fallback") is True
        assert _call(cur, "get_subject_feature", subject, "missing") is None
        assert _call(cur, "get_subject_feature", str(uuid4()), "chat") is False


@pytest.mark.parametrize("function,key", [("settle_job", "job"), ("release_job", "job"), ("get_subject_feature", "x")])
def test_host_functions_restore_context_and_reject_inactive_tenants(pg_store, pg_database_url, function, key):
    service = _service(pg_store)
    subject = str(uuid4())
    service.add_credits(subject, 10, idempotency_key="seed")
    service.hold_job(subject, "job", job_key="job")
    other_tenant = str(uuid4())
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT bursar.create_tenant(%s, 'other-tenant', 'Other', 'live')", (other_tenant,))
        cur.execute(
            "SELECT set_config('bursar.tenant_id', %s, true), "
            "set_config('bursar.provider_environment', 'live', true), "
            "set_config('bursar.mutation_context', 'host', true), "
            "set_config('bursar.assignment_reason', 'host-reason', true), "
            "set_config('bursar.usage_backend', 'clickhouse', true)",
            (other_tenant,),
        )
        _call(cur, function, subject, key)
        cur.execute(
            "SELECT current_setting('bursar.tenant_id'), current_setting('bursar.provider_environment'), "
            "current_setting('bursar.mutation_context'), current_setting('bursar.assignment_reason'), "
            "current_setting('bursar.usage_backend')"
        )
        assert cur.fetchone() == (other_tenant, "live", "host", "host-reason", "clickhouse")
        cur.execute("SELECT bursar.set_tenant_status(%s, 'suspended')", (other_tenant,))
        for tenant in ("other-tenant", "missing-tenant"):
            cur.execute("SAVEPOINT invalid_tenant")
            with pytest.raises(psycopg2.errors.ObjectNotInPrerequisiteState, match="not provisioned or active"):
                _call(cur, function, subject, key, tenant)
            cur.execute("ROLLBACK TO SAVEPOINT invalid_tenant")


def test_host_function_grants(pg_database_url):
    signatures = [
        "bursar.provision_subject_account_on_insert()",
        "bursar.settle_job(text,uuid,text)",
        "bursar.release_job(text,uuid,text)",
        "bursar.get_subject_feature(text,uuid,text)",
    ]
    role = "host_" + uuid4().hex
    subject = str(uuid4())
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
        for signature in signatures:
            cur.execute(
                "SELECT has_function_privilege('bursar_client', %s, 'EXECUTE'), "
                "has_function_privilege('bursar_operator', %s, 'EXECUTE'), "
                "EXISTS (SELECT FROM aclexplode((SELECT proacl FROM pg_proc WHERE oid = %s::regprocedure)) "
                "WHERE grantee = 0 AND privilege_type = 'EXECUTE'), "
                "EXISTS (SELECT FROM aclexplode((SELECT proacl FROM pg_proc WHERE oid = %s::regprocedure)) "
                "WHERE grantee = session_user::regrole AND privilege_type = 'EXECUTE')",
                (signature, signature, signature, signature),
            )
            assert cur.fetchone() == (False, False, False, True)
        cur.execute(sql.SQL("GRANT USAGE ON SCHEMA bursar TO {} ").format(sql.Identifier(role)))
        for caller in ("bursar_client", role):
            cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(caller)))
            for function in ("settle_job", "release_job", "get_subject_feature"):
                cur.execute("SAVEPOINT denied_call")
                with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                    _call(cur, function, subject, "missing")
                cur.execute("ROLLBACK TO SAVEPOINT denied_call")
            cur.execute("RESET ROLE")
        cur.execute("SET LOCAL ROLE bursar_runtime")
        for signature in signatures:
            cur.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}").format(sql.SQL(signature), sql.Identifier(role)))
        cur.execute("RESET ROLE")
        cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
        assert _call(cur, "release_job", subject, "missing") is None
        assert _call(cur, "get_subject_feature", subject, "missing") is None
        with pytest.raises(psycopg2.errors.ObjectNotInPrerequisiteState, match="missing_lease"):
            _call(cur, "settle_job", subject, "missing")
        conn.rollback()

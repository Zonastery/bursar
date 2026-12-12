"""End-to-end shared-table tenant isolation regressions."""

from copy import deepcopy
from decimal import Decimal
from uuid import UUID, uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from bursar.billing.postgres.store import PostgresBillingStore
from bursar.credits.postgres.store import PostgresStore, run_migrations
from bursar.credits.store import StoreError
from bursar.storage import BursarRuntimeOptions, BursarRuntimeStartOptions, create_bursar_runtime
from tests.conftest import TEST_TENANT_ID, TEST_TENANT_SLUG
from tests.test_store_integration import CONFIG

pytestmark = [pytest.mark.integration, pytest.mark.security]

SECOND_TENANT_ID = "00000000-0000-0000-0000-000000000002"
SHARED_SUBJECT_ID = "00000000-0000-0000-0000-000000000099"

OPERATOR_FUNCTIONS = (
    "bursar.abort_usage_backend_cutover(uuid)",
    "bursar.begin_usage_backend_cutover(uuid,text,timestamptz)",
    "bursar.finish_usage_backend_cutover(uuid,text,bigint)",
    "bursar.import_usage_cutover_item(uuid,jsonb)",
    "bursar.list_usage_cutover_postgres(uuid,timestamptz,uuid,integer)",
    "bursar.verify_usage_cutover_item(uuid,uuid,timestamptz,text)",
    (
        "bursar.configure_storage(integer,integer,integer,integer,integer,"
        "integer,integer,integer,integer,integer,integer,integer,integer,"
        "integer)"
    ),
    "bursar.claim_outbox_events(integer,integer,text[],uuid)",
    "bursar.claim_tenant_outbox_events(uuid,integer,integer,text[])",
    "bursar.export_usage_charge(uuid)",
    "bursar.export_billing_event_payload(uuid)",
    "bursar.complete_outbox_event(bigint,uuid,uuid)",
    "bursar.archive_billing_event_payload(uuid,text,text)",
    "bursar.fail_outbox_event(bigint,uuid,text,integer,integer,uuid)",
    "bursar.run_storage_partition_maintenance(text,timestamptz)",
    "bursar.run_storage_maintenance(timestamptz,boolean)",
    "bursar.maybe_run_storage_maintenance(timestamptz)",
    "bursar.secure_tenant_partition(regclass)",
    "bursar.require_outbox_tenant(uuid)",
    "bursar.usage_charge_export_json(bursar.credit_usage_charges,uuid,bursar.usage_charge_payloads,boolean)",
    "bursar.create_tenant(uuid,text,text,text)",
    "bursar.get_tenant_context_by_slug(text)",
    "bursar.set_tenant_status(uuid,text)",
)


def _ensure_second_tenant(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT bursar.create_tenant(%s, %s, %s, 'test')",
            (SECOND_TENANT_ID, "second-tenant", "Second tenant"),
        )


def test_tenant_provisioning_rejects_slug_reuse_with_another_id(
    pg_database_url: str,
) -> None:
    with (
        psycopg2.connect(pg_database_url) as connection,
        connection.cursor() as cursor,
        pytest.raises(
            psycopg2.errors.UniqueViolation,
            match="tenant slug is already assigned to another id",
        ),
    ):
        cursor.execute(
            "SELECT bursar.create_tenant(%s, %s, %s, 'test')",
            (SECOND_TENANT_ID, TEST_TENANT_SLUG, "Wrong identity"),
        )


def test_bursar_roles_are_fail_closed(pg_database_url: str) -> None:
    owners = ["bursar_operator_runtime", "bursar_partition_runtime", "bursar_runtime"]
    roles = ["bursar_client", "bursar_operator", *owners]
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT r.rolname
            FROM pg_roles AS r
            WHERE r.rolname = ANY(%s)
              AND NOT (r.rolcanlogin OR r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
                       OR r.rolinherit OR r.rolreplication OR r.rolbypassrls)
              AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid)
              AND EXISTS (
                  SELECT FROM pg_auth_members
                  WHERE roleid = r.oid AND member = current_user::regrole
                    AND set_option AND NOT inherit_option AND NOT admin_option
              )
            ORDER BY r.rolname
            """,
            (roles,),
        )
        assert [name for (name,) in cursor] == roles

        # Every private owner's future functions must also deny PUBLIC execution.
        cursor.execute(
            """
            SELECT defaclrole::regrole::text AS owner
            FROM pg_default_acl
            WHERE defaclrole::regrole::text = ANY(%s)
              AND defaclnamespace = 0 AND defaclobjtype = 'f'
              AND NOT EXISTS (SELECT FROM aclexplode(defaclacl) WHERE grantee = 0)
            ORDER BY owner
            """,
            (owners,),
        )
        assert [name for (name,) in cursor] == owners


def test_migrations_accept_a_set_only_least_privilege_client(
    pg_database_url: str,
) -> None:
    suffix = uuid4().hex[:16]
    database_name = f"bursar_role_contract_{suffix}"
    client_role = f"bursar_app_{suffix}"
    client_password = uuid4().hex
    admin_dsn = make_dsn(pg_database_url, dbname="postgres")
    pristine_dsn = make_dsn(pg_database_url, dbname=database_name)
    client_dsn = make_dsn(
        pristine_dsn,
        user=client_role,
        password=client_password,
    )
    role_created = False
    database_created = False

    admin = psycopg2.connect(admin_dsn)
    try:
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN PASSWORD %s NOSUPERUSER NOCREATEDB "
                    "NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS"
                ).format(sql.Identifier(client_role)),
                (client_password,),
            )
            role_created = True
            cursor.execute(
                sql.SQL("GRANT bursar_client TO {} WITH INHERIT FALSE, SET TRUE").format(sql.Identifier(client_role))
            )
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
            database_created = True

        # The caller membership exists before this database's baseline runs.
        # Migration validation must accept it without weakening the role.
        run_migrations(pristine_dsn)
        with psycopg2.connect(pristine_dsn) as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE bursar_operator")
            cursor.execute(
                "SELECT bursar.create_tenant(%s, %s, %s, 'test')",
                (TEST_TENANT_ID, "role-contract", "Role contract"),
            )

        runtime = create_bursar_runtime(
            BursarRuntimeOptions(
                postgres=client_dsn,
                tenant_id=UUID(TEST_TENANT_ID),
                tenant_slug="role-contract",
                provider_environment="test",
            )
        )
        try:
            runtime.start(BursarRuntimeStartOptions(load_catalog=False))
        finally:
            runtime.close()

        with psycopg2.connect(client_dsn) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT rolname FROM pg_roles
                WHERE rolname IN ('bursar_client', 'bursar_operator', 'bursar_runtime',
                                  'bursar_operator_runtime', 'bursar_partition_runtime')
                  AND pg_has_role(session_user, oid, 'SET')
                """
            )
            assert cursor.fetchall() == [("bursar_client",)]
            cursor.execute("SET LOCAL ROLE bursar_client")
            cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
            cursor.execute(
                "SELECT bursar.tenant_slug_matches('role-contract'), "
                "bursar.tenant_slug_matches('missing'), bursar.tenant_slug_matches(NULL)"
            )
            assert cursor.fetchone() == (True, False, False)
            cursor.execute(
                "SELECT balance FROM bursar.get_credit_state(%s)",
                (SHARED_SUBJECT_ID,),
            )
            assert cursor.fetchone() is None

            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute("SELECT count(*) FROM bursar.tenants")

        with psycopg2.connect(client_dsn) as connection, connection.cursor() as cursor:
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute("SET LOCAL ROLE bursar_operator")
    finally:
        admin.close()
        cleanup = psycopg2.connect(admin_dsn)
        try:
            cleanup.autocommit = True
            with cleanup.cursor() as cursor:
                if database_created:
                    cursor.execute(
                        "SELECT pg_terminate_backend(pid) "
                        "FROM pg_stat_activity "
                        "WHERE datname = %s AND pid <> pg_backend_pid()",
                        (database_name,),
                    )
                    cursor.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database_name)))
                if role_created:
                    cursor.execute(sql.SQL("REVOKE bursar_client FROM {}").format(sql.Identifier(client_role)))
                    cursor.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(client_role)))
        finally:
            cleanup.close()


def test_provider_environment_fails_closed_without_transaction_context(
    pg_database_url: str,
) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.provider_environment', '', true)")
        with pytest.raises(
            psycopg2.errors.InvalidParameterValue,
            match="bursar provider environment is required",
        ):
            cursor.execute("SELECT bursar.current_provider_environment()")

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s::uuid, 'test')", (TEST_TENANT_ID,))
        cursor.execute("SELECT bursar.current_provider_environment()")
        assert cursor.fetchone() == ("test",)


def test_tenant_aware_host_trigger_assigns_default_plan_and_signup_grants(
    pg_database_url: str,
) -> None:
    _ensure_second_tenant(pg_database_url)
    subject_id = "00000000-0000-0000-0000-000000000101"
    config = deepcopy(CONFIG)
    config["catalog"] = {"default_plan": "pro"}
    config["credits"]["grant_programs"] = {
        "welcome": {
            "trigger": "account_created",
            "eligibility": {"plans": ["pro"]},
            "awards": [
                {
                    "recipient": "subject",
                    "amount": "2",
                    "bucket": "purchased",
                }
            ],
            "max_awards_per_subject": 1,
            "idempotency_scope": "subject",
        }
    }
    store = PostgresStore(
        pg_database_url,
        tenant_id=TEST_TENANT_ID,
        provider_environment="test",
    )
    try:
        store.publish_and_activate_catalog(config, "host-trigger")
    finally:
        store.close()

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                """
                CREATE TEMP TABLE host_trigger_users (
                    id uuid PRIMARY KEY
                );
                CREATE TRIGGER host_trigger_account_created
                AFTER INSERT ON host_trigger_users
                FOR EACH ROW
                EXECUTE FUNCTION
                    bursar.provision_subject_account_on_insert({});
                """
            ).format(sql.Literal(TEST_TENANT_SLUG))
        )
        cursor.execute(
            """
            SELECT set_config('bursar.tenant_id', %s, true),
                   set_config('bursar.provider_environment', 'sandbox', true),
                   set_config('bursar.mutation_context', 'host', true),
                   set_config('bursar.assignment_reason', 'host', true)
            """,
            (SECOND_TENANT_ID,),
        )
        # A repeated notification must neither double-grant nor rebind the host.
        for _ in range(2):
            cursor.execute("INSERT INTO host_trigger_users(id) VALUES (%s)", (subject_id,))
            cursor.execute(
                """
                SELECT current_setting('bursar.tenant_id'),
                       current_setting('bursar.provider_environment'),
                       current_setting('bursar.mutation_context'),
                       current_setting('bursar.assignment_reason')
                """
            )
            assert cursor.fetchone() == (SECOND_TENANT_ID, "sandbox", "host", "host")
            cursor.execute("DELETE FROM host_trigger_users WHERE id = %s", (subject_id,))
        cursor.execute(
            """
            SELECT plan.plan_key, account.balance
            FROM bursar.credit_accounts AS account
            JOIN bursar.account_plan_assignments AS assignment
              ON assignment.account_id = account.id
             AND assignment.tenant_id = account.tenant_id
            JOIN bursar.catalog_plans AS plan
              ON plan.id = assignment.plan_id
             AND plan.tenant_id = assignment.tenant_id
            WHERE account.tenant_id = %s
              AND account.subject_id = %s
              AND account.account_kind = 'personal'
            """,
            (TEST_TENANT_ID, subject_id),
        )
        assert cursor.fetchone() == ("pro", Decimal("2"))

        cursor.execute(
            """
            SELECT count(*)
            FROM bursar.grant_award_executions AS execution
            JOIN bursar.grant_program_events AS event
              ON event.id = execution.grant_event_id
            WHERE execution.tenant_id = %s
              AND event.subject_id = %s
            """,
            (TEST_TENANT_ID, subject_id),
        )
        assert cursor.fetchone() == (1,)


def test_tenant_aware_host_trigger_rejects_unknown_tenant(
    pg_database_url: str,
) -> None:
    with (
        psycopg2.connect(pg_database_url) as connection,
        connection.cursor() as cursor,
        pytest.raises(
            psycopg2.errors.ObjectNotInPrerequisiteState,
            match="Bursar tenant is not provisioned or active",
        ),
    ):
        cursor.execute(
            """
            CREATE TEMP TABLE unknown_tenant_trigger_users (
                id uuid PRIMARY KEY
            );
            CREATE TRIGGER unknown_tenant_account_created
            AFTER INSERT ON unknown_tenant_trigger_users
            FOR EACH ROW
            EXECUTE FUNCTION
                bursar.provision_subject_account_on_insert('missing-tenant');
            INSERT INTO unknown_tenant_trigger_users(id)
            VALUES ('00000000-0000-0000-0000-000000000102');
            """
        )


def test_tenants_isolate_catalog_credit_and_provider_idempotency(
    pg_database_url: str,
) -> None:
    _ensure_second_tenant(pg_database_url)

    first = PostgresStore(
        pg_database_url,
        tenant_id=TEST_TENANT_ID,
        provider_environment="test",
    )
    second = PostgresStore(
        pg_database_url,
        tenant_id=SECOND_TENANT_ID,
        provider_environment="test",
    )
    first_billing = PostgresBillingStore(
        pg_database_url,
        tenant_id=TEST_TENANT_ID,
        provider_environment="test",
    )
    second_billing = PostgresBillingStore(
        pg_database_url,
        tenant_id=SECOND_TENANT_ID,
        provider_environment="test",
    )
    try:
        first_catalog_id = first.publish_and_activate_catalog(CONFIG, "first")
        assert second.get_active_catalog() is None
        second_catalog_id = second.publish_and_activate_catalog(CONFIG, "second")

        assert first_catalog_id != second_catalog_id
        first_active = first.get_active_catalog()
        second_active = second.get_active_catalog()
        assert first_active is not None
        assert second_active is not None
        assert first_active.version == 1
        assert second_active.version == 1

        first.add_credits(
            SHARED_SUBJECT_ID,
            Decimal("10"),
            idempotency_key="same-credit-key",
        )
        second.add_credits(
            SHARED_SUBJECT_ID,
            Decimal("20"),
            idempotency_key="same-credit-key",
        )
        assert first.get_balance(SHARED_SUBJECT_ID).balance == Decimal("10")
        assert second.get_balance(SHARED_SUBJECT_ID).balance == Decimal("20")

        first_claim = first_billing.claim_billing_event(
            "stripe",
            "same-provider-event",
            "invoice.paid",
        )
        second_claim = second_billing.claim_billing_event(
            "stripe",
            "same-provider-event",
            "invoice.paid",
        )
        assert first_claim.status == "claimed"
        assert second_claim.status == "claimed"
        assert first_claim.billing_event_id != second_claim.billing_event_id

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT bursar.set_tenant_status(%s, 'suspended')",
                (SECOND_TENANT_ID,),
            )
        with pytest.raises(StoreError, match="inactive"):
            second.get_balance(SHARED_SUBJECT_ID)
        with pytest.raises(StoreError):
            second.add_credits(
                SHARED_SUBJECT_ID,
                Decimal("1"),
                idempotency_key="blocked-while-suspended",
            )
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT bursar.set_tenant_status(%s, 'active')",
                (SECOND_TENANT_ID,),
            )
        assert second.get_balance(SHARED_SUBJECT_ID).balance == Decimal("20")
    finally:
        first.close()
        second.close()
        first_billing.close()
        second_billing.close()


def test_tenant_rpc_fails_closed_without_context(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET ROLE bursar_client")
        with pytest.raises(psycopg2.Error) as exc_info:
            cursor.execute(
                """
                SELECT * FROM bursar.post_credit(
                    %s,
                    'adjustment',
                    1,
                    'tenant-context-test',
                    'tenant-context-test'
                )
                """,
                (SHARED_SUBJECT_ID,),
            )
        assert exc_info.value.pgcode == "28000"


def test_client_reads_only_the_bound_tenant_and_environment(pg_database_url: str) -> None:
    _ensure_second_tenant(pg_database_url)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        # Both tenants reuse the same subject. Include a wrong-environment
        # record so the test cannot pass on a tenant predicate alone.
        for tenant in (TEST_TENANT_ID, SECOND_TENANT_ID):
            cursor.execute("INSERT INTO bursar.subjects(tenant_id, id) VALUES (%s, %s)", (tenant, SHARED_SUBJECT_ID))
            cursor.execute(
                """
                INSERT INTO bursar.billing_customers(
                    tenant_id, subject_id, provider, provider_environment, provider_customer_id
                )
                SELECT %s, %s, 'stripe', env, %s || '-' || env FROM unnest(ARRAY['test', 'live']) AS env
                """,
                (tenant, SHARED_SUBJECT_ID, tenant),
            )

        cursor.execute("SET LOCAL ROLE bursar_client")
        for tenant in (TEST_TENANT_ID, SECOND_TENANT_ID):
            cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (tenant,))
            cursor.execute("SELECT id::text FROM bursar.bound_tenant")
            assert cursor.fetchall() == [(tenant,)]
            cursor.execute("SELECT provider_customer_id FROM bursar.billing_customers")
            assert cursor.fetchall() == [(f"{tenant}-test",)]
            cursor.execute("SELECT provider_customer_id FROM bursar.get_billing_customer(%s)", (SHARED_SUBJECT_ID,))
            assert cursor.fetchall() == [(f"{tenant}-test",)]

        for statement in (
            "SELECT metadata FROM bursar.billing_customers",
            "SELECT signup_receipt FROM bursar.credit_accounts",
            "SELECT checkout_url FROM bursar.billing_checkout_intents",
            "SELECT id FROM bursar.billing_credit_grants",
            "SELECT grant_id FROM bursar.billing_refund_grants",
            "SELECT claim_token FROM bursar.billing_events",
            "SELECT metadata FROM bursar.usage_charge_payloads",
            "UPDATE bursar.credit_accounts SET balance = 0",
            "DELETE FROM bursar.billing_preferences",
        ):
            cursor.execute("SAVEPOINT forbidden")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute(statement)
            cursor.execute("ROLLBACK TO SAVEPOINT forbidden")

        cursor.execute("SET LOCAL bursar.provider_environment = 'live'")
        for statement in (
            "SELECT email FROM bursar.billing_customers",
            "SELECT bursar.check_usage_backend('postgres')",
            "INSERT INTO bursar.credit_plan_migrations (to_plan_id) VALUES (gen_random_uuid())",
        ):
            cursor.execute("SAVEPOINT wrong_environment")
            with pytest.raises(psycopg2.Error) as invalid:
                cursor.execute(statement)
            assert invalid.value.pgcode == "PZ001"
            cursor.execute("ROLLBACK TO SAVEPOINT wrong_environment")


def test_runtime_checks_tenant_and_environment_on_reads_and_writes(pg_database_url: str) -> None:
    _ensure_second_tenant(pg_database_url)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_runtime")
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute(
            """
            SELECT has_column_privilege('bursar.tenants', 'id', 'SELECT'),
                   has_column_privilege('bursar.tenants', 'display_name', 'SELECT'),
                   has_table_privilege('bursar.tenants', 'INSERT,UPDATE,DELETE'),
                   has_table_privilege('bursar.usage_backend_cutover_items', 'SELECT,INSERT,UPDATE,DELETE'),
                   has_table_privilege('bursar.credit_ledger_entries', 'DELETE')
            """
        )
        assert cursor.fetchone() == (True, False, False, False, False)

        cursor.execute("INSERT INTO bursar.subjects DEFAULT VALUES RETURNING id")
        subject = cursor.fetchone()
        assert subject is not None
        cursor.execute("SAVEPOINT insert_other_tenant")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="row-level security"):
            cursor.execute("INSERT INTO bursar.subjects (tenant_id) VALUES (%s)", (SECOND_TENANT_ID,))
        cursor.execute("ROLLBACK TO SAVEPOINT insert_other_tenant")

        cursor.execute("SAVEPOINT move_subject")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="permission denied"):
            cursor.execute("UPDATE bursar.subjects SET tenant_id = %s WHERE id = %s", (SECOND_TENANT_ID, subject[0]))
        cursor.execute("ROLLBACK TO SAVEPOINT move_subject")

        cursor.execute("SET LOCAL bursar.provider_environment = 'live'")
        with pytest.raises(psycopg2.Error, match="provider environment does not match") as error:
            cursor.execute("SELECT id FROM bursar.subjects WHERE id = %s", (subject[0],))
        assert error.value.pgcode == "PZ001"
        connection.rollback()


def test_tenant_cannot_reference_or_update_another_tenants_subject(pg_database_url: str) -> None:
    _ensure_second_tenant(pg_database_url)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_runtime")
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (SECOND_TENANT_ID,))
        cursor.execute("INSERT INTO bursar.subjects DEFAULT VALUES RETURNING id")
        other_subject = cursor.fetchone()
        assert other_subject is not None

        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute("UPDATE bursar.subjects SET pseudonymized_at = now() WHERE id = %s", other_subject)
        assert cursor.rowcount == 0
        with pytest.raises(psycopg2.errors.ForeignKeyViolation):
            cursor.execute(
                "INSERT INTO bursar.credit_accounts (subject_id, account_kind) VALUES (%s, 'personal')",
                other_subject,
            )


def test_operator_can_change_status_but_not_move_work_or_change_environment(pg_database_url: str) -> None:
    _ensure_second_tenant(pg_database_url)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator_runtime")
        cursor.execute("UPDATE bursar.tenants SET status = 'suspended' WHERE id = %s", (SECOND_TENANT_ID,))
        assert cursor.rowcount == 1
        cursor.execute("SAVEPOINT reassign")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            cursor.execute("UPDATE bursar.event_outbox SET tenant_id = %s", (TEST_TENANT_ID,))
        cursor.execute("ROLLBACK TO SAVEPOINT reassign")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            cursor.execute("UPDATE bursar.tenants SET provider_environment = 'live' WHERE id = %s", (TEST_TENANT_ID,))


def test_operator_reads_account_identity_but_cannot_read_balances(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_operator_runtime")
        cursor.execute("SELECT tenant_id, id, subject_id FROM bursar.credit_accounts LIMIT 1")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            cursor.execute("SELECT balance FROM bursar.credit_accounts LIMIT 1")


def test_tenant_outbox_claim_does_not_take_other_tenant_work(
    pg_database_url: str,
) -> None:
    _ensure_second_tenant(pg_database_url)
    first_billing = PostgresBillingStore(
        pg_database_url,
        tenant_id=TEST_TENANT_ID,
        provider_environment="test",
    )
    second_billing = PostgresBillingStore(
        pg_database_url,
        tenant_id=SECOND_TENANT_ID,
        provider_environment="test",
    )
    first_event = first_billing.claim_billing_event(
        "stripe",
        "storage-first",
        "invoice.paid",
        {"tenant": "first"},
    )
    second_event = second_billing.claim_billing_event(
        "stripe",
        "storage-second",
        "invoice.paid",
        {"tenant": "second"},
    )
    assert first_event.billing_event_id is not None
    assert first_event.claim_token is not None
    assert second_event.billing_event_id is not None

    first_billing.complete_billing_event(
        "stripe",
        "storage-first",
        first_event.claim_token,
    )

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        for tenant_id, suffix in (
            (TEST_TENANT_ID, "first"),
            (SECOND_TENANT_ID, "second"),
        ):
            cursor.execute(
                "SELECT set_config('bursar.tenant_id', %s, true), "
                "set_config('bursar.provider_environment', 'test', true)",
                (tenant_id,),
            )
            cursor.execute(
                """
                INSERT INTO bursar.event_outbox(
                    topic,
                    aggregate_type,
                    aggregate_id,
                    idempotency_key,
                    payload
                )
                VALUES (
                    'tenant-test',
                    'tenant-test',
                    %s,
                    %s,
                    '{}'::jsonb
                )
                """,
                (tenant_id, f"tenant-test-{suffix}"),
            )

        cursor.execute("SET ROLE bursar_operator")
        cursor.execute(
            "SELECT set_config('bursar.tenant_id', %s, true), set_config('bursar.provider_environment', 'test', true)",
            (TEST_TENANT_ID,),
        )
        cursor.execute(
            """
            SELECT event_id, tenant_id, claim_token
            FROM bursar.claim_tenant_outbox_events(
                %s,
                10,
                60,
                ARRAY['tenant-test']
            )
            """,
            (TEST_TENANT_ID,),
        )
        claimed = cursor.fetchone()
        assert claimed is not None
        event_id, tenant_id, claim_token = claimed
        assert str(tenant_id) == TEST_TENANT_ID

        # Direct operator calls must validate any supplied scope. A missing
        # scope on the tenant-specific entry points must never mean global.
        for statement, params in (
            ("SELECT * FROM bursar.claim_outbox_events(1, 60, ARRAY['tenant-test'], %s)", (SECOND_TENANT_ID,)),
            ("SELECT bursar.complete_outbox_event(%s, %s, %s)", (event_id, claim_token, SECOND_TENANT_ID)),
            (
                "SELECT bursar.fail_outbox_event(%s, %s, 'Delivery:Failed', 0, 1, %s)",
                (event_id, claim_token, SECOND_TENANT_ID),
            ),
            ("SELECT bursar.complete_tenant_outbox_event(NULL, %s, %s)", (event_id, claim_token)),
            ("SELECT bursar.fail_tenant_outbox_event(NULL, %s, %s, 'Delivery:Failed')", (event_id, claim_token)),
        ):
            cursor.execute("SAVEPOINT bad_scope")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute(statement, params)
            cursor.execute("ROLLBACK TO SAVEPOINT bad_scope")

        cursor.execute("SAVEPOINT unsafe_diagnostic")
        with pytest.raises(psycopg2.errors.InvalidParameterValue):
            cursor.execute("SELECT bursar.fail_outbox_event(%s, %s, 'raw message')", (event_id, claim_token))
        cursor.execute("ROLLBACK TO SAVEPOINT unsafe_diagnostic")

        # Even the correct event/token pair cannot finish another tenant's
        # claim on the scoped path. The global worker still owns that claim.
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (SECOND_TENANT_ID,))
        cursor.execute(
            "SELECT bursar.complete_tenant_outbox_event(%s, %s, %s), "
            "bursar.fail_tenant_outbox_event(%s, %s, %s, 'Delivery:Failed')",
            (SECOND_TENANT_ID, event_id, claim_token) * 2,
        )
        assert cursor.fetchone() == (False, False)
        cursor.execute(
            "SELECT bursar.complete_outbox_event(%s, %s)",
            (event_id, claim_token),
        )
        assert cursor.fetchone() == (True,)
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))

        cursor.execute("SAVEPOINT cross_tenant_claim")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege) as error_info:
            cursor.execute(
                """
                SELECT event_id
                FROM bursar.claim_tenant_outbox_events(
                    %s,
                    10,
                    60,
                    ARRAY['tenant-test']
                )
                """,
                (SECOND_TENANT_ID,),
            )
        assert error_info.value.pgcode == "42501"
        cursor.execute("ROLLBACK TO SAVEPOINT cross_tenant_claim")
        cursor.execute(
            "SELECT set_config('bursar.tenant_id', %s, true), set_config('bursar.provider_environment', 'test', true)",
            (SECOND_TENANT_ID,),
        )
        cursor.execute(
            """
            SELECT event_id, tenant_id, claim_token
            FROM bursar.claim_tenant_outbox_events(
                %s,
                10,
                60,
                ARRAY['tenant-test']
            )
            """,
            (SECOND_TENANT_ID,),
        )
        second_claimed = cursor.fetchone()
        assert second_claimed is not None
        second_outbox_id, second_tenant_id, second_claim_token = second_claimed
        assert str(second_tenant_id) == SECOND_TENANT_ID
        cursor.execute(
            "SELECT bursar.fail_outbox_event(%s, %s, %s, 0, 10)",
            (
                second_outbox_id,
                second_claim_token,
                "outbox_delivery_failed:RuntimeError",
            ),
        )
        assert cursor.fetchone() == (True,)

        cursor.execute(
            "SELECT set_config('bursar.tenant_id', %s, true), set_config('bursar.provider_environment', 'test', true)",
            (TEST_TENANT_ID,),
        )
        cursor.execute(
            "SELECT bursar.export_billing_event_payload(%s)",
            (first_event.billing_event_id,),
        )
        exported = cursor.fetchone()
        assert exported is not None
        assert exported[0]["tenant_id"] == TEST_TENANT_ID
        assert exported[0]["envelope"]["tenant"] == "first"

        cursor.execute(
            "SELECT bursar.archive_billing_event_payload(%s, %s, %s)",
            (
                first_event.billing_event_id,
                "tenants/first/billing-events/storage-first.json",
                "v1",
            ),
        )
        assert cursor.fetchone() == (True,)

    first_billing.close()
    second_billing.close()


def test_only_explicit_bursar_context_selects_a_tenant(
    pg_database_url: str,
) -> None:
    _ensure_second_tenant(pg_database_url)
    first = PostgresStore(
        pg_database_url,
        tenant_id=TEST_TENANT_ID,
        provider_environment="test",
    )
    second = PostgresStore(
        pg_database_url,
        tenant_id=SECOND_TENANT_ID,
        provider_environment="test",
    )
    try:
        first.publish_and_activate_catalog(CONFIG, "context-first")
        second.publish_and_activate_catalog(CONFIG, "context-second")
        first.add_credits(
            SHARED_SUBJECT_ID,
            Decimal("10"),
            idempotency_key="context-first",
        )
        second.add_credits(
            SHARED_SUBJECT_ID,
            Decimal("20"),
            idempotency_key="context-second",
        )

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('host.tenant_id', %s, true)",
                (SECOND_TENANT_ID,),
            )
            cursor.execute(
                "SELECT set_config('bursar.tenant_id', %s, true), "
                "set_config('bursar.provider_environment', 'test', true)",
                (TEST_TENANT_ID,),
            )
            cursor.execute("SELECT bursar.current_tenant_id()")
            assert str(cursor.fetchone()[0]) == TEST_TENANT_ID  # type: ignore[reportOptionalSubscript]

            cursor.execute("SET ROLE bursar_client")
            cursor.execute(
                "SELECT balance FROM bursar.get_credit_state(%s)",
                (SHARED_SUBJECT_ID,),
            )
            assert cursor.fetchone() == (Decimal("10"),)

            cursor.execute(
                "SELECT set_config('bursar.tenant_id', %s, true), "
                "set_config('bursar.provider_environment', 'test', true)",
                (SECOND_TENANT_ID,),
            )
            cursor.execute(
                "SELECT balance FROM bursar.get_credit_state(%s)",
                (SHARED_SUBJECT_ID,),
            )
            assert cursor.fetchone() == (Decimal("20"),)

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT set_config('bursar.tenant_id', '', true)")
            cursor.execute(
                "SELECT set_config('host.tenant_id', %s, true)",
                (SECOND_TENANT_ID,),
            )
            cursor.execute("SELECT bursar.current_tenant_id()")
            assert cursor.fetchone() == (None,)
            cursor.execute("SET ROLE bursar_client")
            cursor.execute("SAVEPOINT missing_context_read")
            with pytest.raises(psycopg2.errors.InvalidAuthorizationSpecification, match="tenant context is required"):
                cursor.execute(
                    "SELECT balance FROM bursar.get_credit_state(%s)",
                    (SHARED_SUBJECT_ID,),
                )
            cursor.execute("ROLLBACK TO SAVEPOINT missing_context_read")
            with pytest.raises(psycopg2.Error) as exc_info:
                cursor.execute(
                    """
                    SELECT * FROM bursar.post_credit(
                        %s,
                        'adjustment',
                        1,
                        'host-context-is-not-authority',
                        'host-context-is-not-authority'
                    )
                    """,
                    (SHARED_SUBJECT_ID,),
                )
            assert exc_info.value.pgcode == "28000"
    finally:
        first.close()
        second.close()


def test_runtime_role_cannot_execute_operator_functions(
    pg_database_url: str,
) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT function_name
            FROM unnest(%s::text[]) AS denied(function_name)
            WHERE has_function_privilege(
                'bursar_runtime',
                function_name,
                'EXECUTE'
            )
            ORDER BY function_name
            """,
            (list(OPERATOR_FUNCTIONS),),
        )
        assert cursor.fetchall() == []

        for allowed_function in (
            "bursar.is_nonempty_bounded_text(text,integer)",
            "bursar.get_credit_state(uuid)",
            "bursar.resolve_active_tenant_for_trigger(text)",
        ):
            cursor.execute(
                "SELECT has_function_privilege('bursar_runtime', %s, 'EXECUTE')",
                (allowed_function,),
            )
            assert cursor.fetchone() == (True,)

        cursor.execute(
            """
            SELECT pg_get_userbyid(function_info.proowner)
            FROM pg_proc AS function_info
            WHERE function_info.oid = 'bursar.get_credit_state(uuid)'::regprocedure
            """
        )
        assert cursor.fetchone() == ("bursar_runtime",)

        cursor.execute(
            """
            SELECT
                has_schema_privilege(
                    'bursar_runtime',
                    'partman',
                    'USAGE'
                ),
                has_schema_privilege(
                    'bursar_operator',
                    'partman',
                    'USAGE'
                ),
                bool_or(function_info.prosecdef)
            FROM pg_proc AS function_info
            JOIN pg_namespace AS namespace_info
              ON namespace_info.oid = function_info.pronamespace
            WHERE namespace_info.nspname = 'partman'
            """
        )
        # pg_partman may retain host-owned PUBLIC EXECUTE ACLs. Neither Bursar
        # role can resolve that schema, and its routines cannot elevate callers.
        assert cursor.fetchone() == (False, False, False)

        cursor.execute(
            """
            SELECT
                pg_get_userbyid(resolver.proowner) <> 'bursar_runtime',
                pg_get_userbyid(trigger_hook.proowner) = 'bursar_runtime',
                has_function_privilege(
                    current_user,
                    trigger_hook.oid,
                    'EXECUTE'
                ),
                has_function_privilege(
                    'bursar_client',
                    trigger_hook.oid,
                    'EXECUTE'
                )
            FROM pg_proc AS resolver
            CROSS JOIN pg_proc AS trigger_hook
            WHERE resolver.oid =
                'bursar.resolve_active_tenant_for_trigger(text)'::regprocedure
              AND trigger_hook.oid =
                'bursar.provision_subject_account_on_insert()'::regprocedure
            """
        )
        assert cursor.fetchone() == (True, True, True, False)


def test_partition_children_are_forced_rls_and_not_client_accessible(
    pg_database_url: str,
) -> None:
    billing = PostgresBillingStore(
        pg_database_url,
        tenant_id=TEST_TENANT_ID,
        provider_environment="test",
    )
    try:
        billing.claim_billing_event(
            "stripe",
            "partition-boundary",
            "invoice.paid",
            {"tenant": "first"},
        )
    finally:
        billing.close()

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT partition_schema, partition_table, table_exists
            FROM partman.show_partition_name(
                'bursar.billing_event_payloads',
                now()::text
            )
            """
        )
        partition_row = cursor.fetchone()
        assert partition_row is not None
        partition_schema, partition_table, table_exists = partition_row
        assert partition_schema == "bursar"
        assert table_exists is True

        cursor.execute(
            """
            SELECT
                table_info.relrowsecurity,
                table_info.relforcerowsecurity
            FROM pg_class AS table_info
            WHERE table_info.oid = %s::regclass
            """,
            (f"{partition_schema}.{partition_table}",),
        )
        assert cursor.fetchone() == (True, True)

        # Cleanup locks rows through the parent. Its column grant for the
        # lock must not permit actual writes, even a no-op reassignment.
        cursor.execute("SET LOCAL ROLE bursar_operator_runtime")
        cursor.execute("SELECT event_id FROM bursar.billing_event_payloads FOR UPDATE SKIP LOCKED")
        assert cursor.fetchone() is not None
        cursor.execute("SAVEPOINT rewrite")
        with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="row-level security"):
            cursor.execute("UPDATE bursar.billing_event_payloads SET event_id = event_id")
        cursor.execute("ROLLBACK TO SAVEPOINT rewrite")

        cursor.execute("SET ROLE bursar_client")
        with pytest.raises(psycopg2.Error) as exc_info:
            cursor.execute(
                sql.SQL("SELECT count(*) FROM {}.{}").format(
                    sql.Identifier(partition_schema),
                    sql.Identifier(partition_table),
                )
            )
        assert exc_info.value.pgcode == "42501"


def test_catalog_activation_and_plan_migration_are_tenant_scoped(
    pg_database_url: str,
) -> None:
    _ensure_second_tenant(pg_database_url)
    migration_config = deepcopy(CONFIG)
    migration_config["plans"]["legacy"] = {
        "display_name": "Legacy",
        "rank": 1,
        "rate_card": "standard",
    }
    first = PostgresStore(
        pg_database_url,
        tenant_id=TEST_TENANT_ID,
        provider_environment="test",
    )
    second = PostgresStore(
        pg_database_url,
        tenant_id=SECOND_TENANT_ID,
        provider_environment="test",
    )
    try:
        first.publish_and_activate_catalog(migration_config, "lock-first")
        second.publish_and_activate_catalog(migration_config, "lock-second")
        first_assignment = first.set_user_plan(SHARED_SUBJECT_ID, "legacy")
        second_assignment = second.set_user_plan(SHARED_SUBJECT_ID, "legacy")
        assert first_assignment.user_id == SHARED_SUBJECT_ID
        assert second_assignment.user_id == SHARED_SUBJECT_ID
        assert first_assignment.plan_key == "legacy"
        assert second_assignment.plan_key == "legacy"
        assert first_assignment.plan_id != second_assignment.plan_id
    finally:
        first.close()
        second.close()

    with (
        psycopg2.connect(pg_database_url) as first_connection,
        psycopg2.connect(pg_database_url) as second_connection,
        first_connection.cursor() as first_cursor,
        second_connection.cursor() as second_cursor,
    ):
        first_cursor.execute(
            "SELECT set_config('bursar.tenant_id', %s, true), set_config('bursar.provider_environment', 'test', true)",
            (TEST_TENANT_ID,),
        )
        first_cursor.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        second_cursor.execute(
            "SELECT set_config('bursar.tenant_id', %s, true), set_config('bursar.provider_environment', 'test', true)",
            (SECOND_TENANT_ID,),
        )
        second_cursor.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        second_cursor.execute("SET LOCAL statement_timeout = '2s'")

        first_cursor.execute(
            """
            SELECT
                (revision).tenant_id::text,
                (revision).revision_no,
                (revision).status::text
            FROM (
                SELECT bursar.activate_catalog_revision(1) AS revision
            ) AS activated
            """
        )
        assert first_cursor.fetchone() == (TEST_TENANT_ID, 1, "active")
        second_cursor.execute(
            """
            SELECT
                (revision).tenant_id::text,
                (revision).revision_no,
                (revision).status::text
            FROM (
                SELECT bursar.activate_catalog_revision(1) AS revision
            ) AS activated
            """
        )
        assert second_cursor.fetchone() == (SECOND_TENANT_ID, 1, "active")

        first_cursor.execute(
            """
            SELECT plan.id
            FROM bursar.catalog_plans AS plan
            JOIN bursar.catalog_revisions AS revision
              ON revision.id = plan.catalog_revision_id
            WHERE plan.plan_key = 'pro'
              AND revision.status = 'active'
              AND plan.tenant_id = %s::uuid
            """,
            (TEST_TENANT_ID,),
        )
        first_target_row = first_cursor.fetchone()
        assert first_target_row is not None
        first_target = first_target_row[0]
        second_cursor.execute(
            """
            SELECT plan.id
            FROM bursar.catalog_plans AS plan
            JOIN bursar.catalog_revisions AS revision
              ON revision.id = plan.catalog_revision_id
            WHERE plan.plan_key = 'pro'
              AND revision.status = 'active'
              AND plan.tenant_id = %s::uuid
            """,
            (SECOND_TENANT_ID,),
        )
        second_target_row = second_cursor.fetchone()
        assert second_target_row is not None
        second_target = second_target_row[0]
        assert first_target != second_target
        assert first_target != first_assignment.plan_id
        assert second_target != second_assignment.plan_id

        first_cursor.execute("SET LOCAL ROLE bursar_client")
        second_cursor.execute("SET LOCAL ROLE bursar_client")
        for column, values in (
            ("tenant_id", (SECOND_TENANT_ID, second_target)),
            ("cursor_account_id", (SHARED_SUBJECT_ID, first_target)),
        ):
            first_cursor.execute("SAVEPOINT forged_request")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                first_cursor.execute(
                    sql.SQL("INSERT INTO bursar.credit_plan_migrations ({}, to_plan_id) VALUES (%s, %s)").format(
                        sql.Identifier(column)
                    ),
                    values,
                )
            first_cursor.execute("ROLLBACK TO SAVEPOINT forged_request")

        for source, target in ((second_assignment.plan_id, first_target), (first_assignment.plan_id, second_target)):
            first_cursor.execute("SAVEPOINT foreign_plan")
            with pytest.raises(psycopg2.errors.ForeignKeyViolation):
                first_cursor.execute(
                    "INSERT INTO bursar.credit_plan_migrations (from_plan_id, to_plan_id) VALUES (%s, %s)",
                    (source, target),
                )
            first_cursor.execute("ROLLBACK TO SAVEPOINT foreign_plan")

        first_cursor.execute(
            "SELECT bursar.start_plan_migration(%s::uuid, %s::uuid)",
            (first_assignment.plan_id, first_target),
        )
        first_migration_row = first_cursor.fetchone()
        assert first_migration_row is not None
        first_migration = first_migration_row[0]
        second_cursor.execute(
            "SELECT bursar.start_plan_migration(%s::uuid, %s::uuid)",
            (second_assignment.plan_id, second_target),
        )
        second_migration_row = second_cursor.fetchone()
        assert second_migration_row is not None
        second_migration = second_migration_row[0]
        assert first_migration != second_migration
        first_cursor.execute("SELECT id FROM bursar.credit_plan_migrations WHERE id = %s", (second_migration,))
        assert first_cursor.fetchone() is None

        first_cursor.execute(
            """
            SELECT migrated, done, next_cursor::text
            FROM bursar.migrate_plan_batch(%s::uuid, 100)
            """,
            (first_migration,),
        )
        first_batch = first_cursor.fetchone()
        assert first_batch is not None
        assert first_batch[:2] == (1, True)
        assert first_batch[2] is not None
        second_cursor.execute(
            """
            SELECT migrated, done, next_cursor::text
            FROM bursar.migrate_plan_batch(%s::uuid, 100)
            """,
            (second_migration,),
        )
        second_batch = second_cursor.fetchone()
        assert second_batch is not None
        assert second_batch[:2] == (1, True)
        assert second_batch[2] is not None
        assert first_batch[2] != second_batch[2]

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                account.tenant_id::text,
                account.subject_id::text,
                account.id::text,
                assignment.plan_id::text,
                assignment.source_type
            FROM bursar.account_plan_assignments AS assignment
            JOIN bursar.credit_accounts AS account
              ON account.id = assignment.account_id
            WHERE account.subject_id = %s::uuid
            ORDER BY account.tenant_id
            """,
            (SHARED_SUBJECT_ID,),
        )
        assert cursor.fetchall() == [
            (
                TEST_TENANT_ID,
                SHARED_SUBJECT_ID,
                first_batch[2],
                str(first_target),
                "migration",
            ),
            (
                SECOND_TENANT_ID,
                SHARED_SUBJECT_ID,
                second_batch[2],
                str(second_target),
                "migration",
            ),
        ]

        cursor.execute(
            """
            SELECT
                tenant_id::text,
                id::text,
                from_plan_id::text,
                to_plan_id::text,
                cursor_account_id::text,
                migrated_count,
                status
            FROM bursar.credit_plan_migrations
            WHERE id IN (%s::uuid, %s::uuid)
            ORDER BY tenant_id
            """,
            (first_migration, second_migration),
        )
        assert cursor.fetchall() == [
            (
                TEST_TENANT_ID,
                str(first_migration),
                first_assignment.plan_id,
                str(first_target),
                first_batch[2],
                1,
                "completed",
            ),
            (
                SECOND_TENANT_ID,
                str(second_migration),
                second_assignment.plan_id,
                str(second_target),
                second_batch[2],
                1,
                "completed",
            ),
        ]

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_client")
        cursor.execute(
            "SELECT set_config('bursar.tenant_id', %s, true), set_config('bursar.provider_environment', 'test', true)",
            (TEST_TENANT_ID,),
        )
        cursor.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        with pytest.raises(
            psycopg2.errors.InvalidParameterValue,
            match="unknown plan migration",
        ) as exc_info:
            cursor.execute(
                "SELECT * FROM bursar.migrate_plan_batch(%s::uuid, 100)",
                (second_migration,),
            )
        assert exc_info.value.pgcode == "22023"
        connection.rollback()


def test_same_revision_uuid_can_be_activated_independently_in_two_tenants(pg_database_url: str) -> None:
    _ensure_second_tenant(pg_database_url)
    shared_revision = str(uuid4())
    tenants = (TEST_TENANT_ID, SECOND_TENANT_ID)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        for tenant in tenants:
            cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (tenant,))
            cursor.execute(
                """
                INSERT INTO bursar.catalog_revisions (id, yaml_schema_version, source_document, digest, label)
                VALUES (%s, 1, '{"version":1}', pg_catalog.sha256(convert_to('{"version":1}', 'UTF8')), %s)
                """,
                (shared_revision, tenant),
            )
            cursor.execute("UPDATE bursar.catalog_revisions SET status = 'published' WHERE tenant_id = %s", (tenant,))

        # A lookup by ID inside the RPC must only activate the caller's revision.
        cursor.execute("SET LOCAL ROLE bursar_client")
        for tenant in tenants:
            cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (tenant,))
            cursor.execute("SELECT label FROM bursar.catalog_history WHERE revision_no = 1")
            assert cursor.fetchall() == [(tenant,)]
            cursor.execute("SELECT label FROM bursar.activate_catalog_revision(1)")
            assert cursor.fetchall() == [(tenant,)]
            cursor.execute("SELECT label FROM bursar.active_catalog_revision()")
            assert cursor.fetchall() == [(tenant,)]

        cursor.execute("RESET ROLE")
        cursor.execute(
            "SELECT tenant_id::text, label FROM bursar.catalog_activation_history "
            "WHERE catalog_revision_id = %s AND deactivated_at IS NULL ORDER BY tenant_id",
            (shared_revision,),
        )
        assert cursor.fetchall() == sorted((tenant, tenant) for tenant in tenants)

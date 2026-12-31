"""Static and database-level checks for the bundled SQL contract."""

from __future__ import annotations

import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import psycopg2
import pytest

from bursar.sql import _get_sql_files

pytestmark = [pytest.mark.integration]
SQL_DIR = Path(__file__).parents[1] / "src" / "bursar" / "sql"
MIGRATION_METADATA_FIELDS = ("Migration", "Purpose", "Depends on", "Security")
METADATA_CONTINUATION_PATTERN = re.compile(r"^--   (?P<value>\S.*)$")


def _migration_metadata(content: str, path: Path) -> dict[str, str]:
    lines = content.splitlines()
    metadata: dict[str, str] = {}
    cursor = 0

    for label in MIGRATION_METADATA_FIELDS:
        pattern = re.compile(rf"^-- {re.escape(label)}: (?P<value>\S.*)$")
        assert cursor < len(lines), f"{path}: missing {label} metadata"
        match = pattern.fullmatch(lines[cursor])
        assert match is not None, f"{path}:{cursor + 1}: expected {label} metadata"

        value_parts = [match.group("value")]
        cursor += 1
        while cursor < len(lines) and lines[cursor].startswith("--   "):
            continuation = METADATA_CONTINUATION_PATTERN.fullmatch(lines[cursor])
            assert continuation is not None, (
                f"{path}:{cursor + 1}: metadata continuation must use nonempty '--   ...' alignment"
            )
            value_parts.append(continuation.group("value"))
            cursor += 1

        metadata[label] = " ".join(value_parts)

    assert cursor < len(lines) and lines[cursor] in {"", "--"}, (
        f"{path}:{cursor + 1}: metadata block must end with a blank separator"
    )
    return metadata


def test_migration_files_are_contiguous_documented_and_self_contained() -> None:
    files = _get_sql_files()
    prefixes = [int(path.stem.split("_", 1)[0]) for path in files]

    assert prefixes == list(range(1, len(files) + 1))
    assert len({path.name for path in files}) == len(files)
    for path in files:
        content = path.read_text(encoding="utf-8")
        assert content.strip(), path
        assert content.endswith("\n"), path

        metadata = _migration_metadata(content, path)
        assert metadata["Migration"] == path.name, path


def test_consolidated_capabilities_are_defined_at_their_origins() -> None:
    origins = {
        "catalog_document_shape_schema": "001_schema_and_types.sql",
        "validate_catalog_pricing_references": "005_constraints.sql",
        "publish_and_activate_catalog": "008_catalog_rpc.sql",
        "post_credit": "009_credit_account_rpc.sql",
        "admit_operation": "013_allowance_charge_rpc.sql",
        "post_usage": "016_operation_charge_rpc.sql",
        "cancel_missing_charge": "016_operation_charge_rpc.sql",
        "create_lease_for_operation": "017_operation_lease_rpc.sql",
        "upsert_billing_customer": "021_billing_customer_rpc.sql",
        "claim_checkout_dispatch": "021_billing_customer_rpc.sql",
        "checkout_session_matches": "021_billing_customer_rpc.sql",
        "get_subject_plan": "024_query_rpc.sql",
        "list_usage_charges_by_reference": "024_query_rpc.sql",
    }
    migrations = {path.name: path.read_text(encoding="utf-8") for path in _get_sql_files()}
    for name, origin in origins.items():
        pattern = re.compile(rf"CREATE(?: OR REPLACE)? FUNCTION\s+bursar\.{name}\s*\(")
        definitions = [filename for filename, content in migrations.items() for _ in pattern.finditer(content)]
        assert definitions == [origin], name

    financial = (SQL_DIR / "003_financial_policy_tables.sql").read_text(encoding="utf-8")
    leases = financial.split("CREATE TABLE bursar.credit_leases (", 1)[1].split("\n);", 1)[0]
    assert "deferred_settlement boolean not null default false" in leases.lower()
    assert "CREATE TABLE bursar.cancelled_charge_keys (" in financial
    billing = (SQL_DIR / "004_billing_tables.sql").read_text(encoding="utf-8")
    checkout = billing.split("CREATE TABLE bursar.billing_checkout_intents (", 1)[1].split("\n);", 1)[0]
    assert "dispatch_started_at timestamptz" in checkout
    security = (SQL_DIR / "029_multitenancy_security.sql").read_text(encoding="utf-8")
    assert "bursar.claim_checkout_dispatch(uuid)" in security
    assert "bursar.list_usage_charges_by_reference(uuid, text, text[])" in security
    assert "bursar.cancel_missing_charge(uuid, text)" in security


def test_greenfield_idempotency_contracts_are_defined_at_their_origins() -> None:
    checkout_table_sql = (SQL_DIR / "004_billing_tables.sql").read_text(encoding="utf-8")
    checkout_rpc_sql = (SQL_DIR / "023_billing_document_rpc.sql").read_text(encoding="utf-8")
    team_table_sql = (SQL_DIR / "003_financial_policy_tables.sql").read_text(encoding="utf-8")
    team_rpc_sql = (SQL_DIR / "018_team_rpc.sql").read_text(encoding="utf-8")
    outbox_index_sql = (SQL_DIR / "007_indexes.sql").read_text(encoding="utf-8")
    outbox_rpc_sql = (SQL_DIR / "028_storage_lifecycle_rpc.sql").read_text(encoding="utf-8")

    assert "operation_key text NOT NULL" in checkout_table_sql
    assert "UNIQUE (\n        tenant_id,\n        subject_id,\n        provider," in checkout_table_sql
    assert "p_operation_key text" in checkout_rpc_sql
    assert "AND existing.operation_key = p_operation_key" in checkout_rpc_sql
    assert "AND existing.request_digest = p_request_digest" not in checkout_rpc_sql
    assert "checkout intent idempotency conflict" not in checkout_rpc_sql
    assert "Commerce callers compare the returned stored" in checkout_rpc_sql
    assert "creation_idempotency_key text NOT NULL" in team_table_sql
    assert "creation_request_digest bytea NOT NULL" in team_table_sql
    assert "ON CONFLICT (tenant_id, creation_idempotency_key)" in team_rpc_sql
    assert "'idempotency_conflict'::text" in team_rpc_sql
    assert "event_outbox_tenant_claimable_idx" in outbox_index_sql
    assert "CREATE FUNCTION bursar.renew_tenant_outbox_claim(" in outbox_rpc_sql
    assert "CREATE FUNCTION bursar.requeue_outbox_dead_letter(" in outbox_rpc_sql


def test_plan_change_recovery_is_defined_at_its_origins() -> None:
    tables = (SQL_DIR / "004_billing_tables.sql").read_text(encoding="utf-8")
    queries = (SQL_DIR / "024_query_rpc.sql").read_text(encoding="utf-8")
    lifecycle = (SQL_DIR / "025_plan_migration_rpc.sql").read_text(encoding="utf-8")
    security = "".join((SQL_DIR / "029_multitenancy_security.sql").read_text(encoding="utf-8").split())

    assert "quote_fingerprint text CHECK (" in tables
    assert "bursar.is_nonempty_bounded_text(quote_fingerprint, 255)" in tables
    assert lifecycle.count("CREATE FUNCTION bursar.open_subscription_change(") == 1
    assert "p_quote_fingerprint text" in lifecycle
    assert "change_row.quote_fingerprint IS DISTINCT FROM p_quote_fingerprint" in lifecycle
    assert "provider_outcome_unknown" in lifecycle
    assert "CREATE FUNCTION bursar.find_billing_subscription_change(" in queries
    assert "bursar.open_subscription_change(uuid,uuid,timestamptz,text,text,text,text,text)" in security
    assert "bursar.find_billing_subscription_change(text,text,text)" in security


def test_greenfield_billing_fixes_are_defined_at_their_origins() -> None:
    billing_sql = (SQL_DIR / "019_billing_lifecycle_rpc.sql").read_text(encoding="utf-8")
    billing_tables_sql = (SQL_DIR / "004_billing_tables.sql").read_text(encoding="utf-8")
    plan_sql = (SQL_DIR / "025_plan_migration_rpc.sql").read_text(encoding="utf-8")
    security_sql = "".join((SQL_DIR / "029_multitenancy_security.sql").read_text(encoding="utf-8").split())
    generic_unassign_sql = plan_sql.split("CREATE FUNCTION bursar.unassign_plan(", 1)[1].split(
        "CREATE FUNCTION bursar.replace_subscription_entitlement_if_source(", 1
    )[0]
    source_unassign_sql = plan_sql.split("CREATE FUNCTION bursar.replace_subscription_entitlement_if_source(", 1)[
        1
    ].split("CREATE FUNCTION bursar.reconcile_subscription_entitlement(", 1)[0]

    assert "CREATE FUNCTION bursar.select_entitlement_source(" not in billing_sql
    credits_sql = (SQL_DIR / "022_billing_credit_recharge_rpc.sql").read_text(encoding="utf-8")
    assert "e.balance_after::numeric" in credits_sql
    assert "bursar.create_billing_credit_grant(" not in security_sql
    assert "bursar.post_billing_refund(" not in security_sql
    assert "FROM bursar.credit_accounts AS account" in generic_unassign_sql
    assert "bursar.account_for_subject" not in generic_unassign_sql
    assert "bursar.account_for_subject" not in source_unassign_sql
    assert "WHERE account_id = p_account_id" in source_unassign_sql
    assert "AND source_type = 'subscription'" in source_unassign_sql
    assert "AND source_id = p_subscription_id" in source_unassign_sql
    assert "CREATE FUNCTION bursar.reconcile_subscription_entitlement(" in plan_sql
    assert "p_billing_event_id uuid" in plan_sql
    assert "subscription.status = p_expected_status" in plan_sql
    assert "subscription.provider_updated_at IS NOT DISTINCT FROM" in plan_sql
    assert "RETURN 'stale'" in plan_sql
    assert "RETURN 'applied'" in plan_sql
    assert "RETURN CASE WHEN v_replaced THEN 'revoked' ELSE 'preserved' END" in plan_sql
    assert "entitlement_billing_event_id" in billing_tables_sql
    assert "entitlement_provider_updated_at" in billing_tables_sql
    reconcile_sql = plan_sql.split("CREATE FUNCTION bursar.reconcile_subscription_entitlement(", 1)[1].split(
        "CREATE FUNCTION bursar.expire_subscription_grace_period(", 1
    )[0]
    assert reconcile_sql.index("FROM bursar.subjects AS subject") < reconcile_sql.index(
        "FROM bursar.credit_accounts AS account"
    )
    assert reconcile_sql.index("FROM bursar.credit_accounts AS account") < reconcile_sql.index(
        "FROM bursar.billing_subscriptions AS subscription",
        reconcile_sql.index("FROM bursar.credit_accounts AS account"),
    )
    advance_sql = plan_sql.split("CREATE FUNCTION bursar.advance_subscription_change(", 1)[1]
    assert "bursar.account_plan_assignments" not in advance_sql
    assert "CREATE FUNCTION bursar.expire_subscription_grace_period(" in plan_sql
    expiry_sql = plan_sql.split("CREATE FUNCTION bursar.expire_subscription_grace_period(", 1)[1].split(
        "CREATE FUNCTION bursar.set_plan_revision_pin(", 1
    )[0]
    assert expiry_sql.index("FROM bursar.subjects AS subject") < expiry_sql.index(
        "FROM bursar.credit_accounts AS account"
    )
    assert expiry_sql.index("FROM bursar.credit_accounts AS account") < expiry_sql.index(
        "UPDATE bursar.billing_subscriptions AS subscription"
    )
    assert "AND subscription.subject_id = p_subject_id" in expiry_sql
    assert "AND grace_ends_at = p_expected_grace_ends_at" in expiry_sql
    assert "AND grace_expired_at IS NULL" in expiry_sql

    assert "bursar.replace_subscription_entitlement_if_source(uuid,uuid,uuid,text)" not in security_sql
    assert (
        "bursar.reconcile_subscription_entitlement(uuid,uuid,uuid,"
        "bursar.billing_subscription_status,timestamptz,timestamptz,boolean,text)" in security_sql
    )
    assert "bursar.expire_subscription_grace_period(uuid,uuid,timestamptz,timestamptz)" in security_sql


def test_migration_ledger_exactly_matches_the_greenfield_baseline(
    pg_database_url: str,
) -> None:
    expected = [(path.name, hashlib.sha256(path.read_bytes()).hexdigest()) for path in _get_sql_files()]

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT version, checksum FROM bursar.schema_migrations ORDER BY version")
        assert cursor.fetchall() == expected


def test_bursar_caller_roles_are_least_privilege_and_public_is_revoked(
    pg_database_url: str,
) -> None:
    operator_signatures = (
        (
            "bursar.configure_storage(integer,integer,integer,integer,integer,"
            "integer,integer,integer,integer,integer,integer,integer,integer,integer)"
        ),
        "bursar.claim_outbox_events(integer,integer,text[],uuid)",
        "bursar.claim_tenant_outbox_events(uuid,integer,integer,text[])",
        "bursar.renew_tenant_outbox_claim(uuid,bigint,uuid,integer)",
        "bursar.complete_tenant_outbox_event(uuid,bigint,uuid)",
        "bursar.fail_tenant_outbox_event(uuid,bigint,uuid,text,integer,integer)",
        "bursar.require_outbox_tenant(uuid)",
        "bursar.requeue_outbox_dead_letter(uuid,bigint)",
        "bursar.export_usage_charge(uuid)",
        "bursar.export_billing_event_payload(uuid)",
        "bursar.complete_outbox_event(bigint,uuid,uuid)",
        "bursar.archive_billing_event_payload(uuid,text,text)",
        "bursar.fail_outbox_event(bigint,uuid,text,integer,integer,uuid)",
        "bursar.run_storage_partition_maintenance(text,timestamptz)",
        "bursar.run_storage_maintenance(timestamptz,boolean)",
        "bursar.maybe_run_storage_maintenance(timestamptz)",
        "bursar.create_tenant(uuid,text,text,text)",
        "bursar.get_tenant_context_by_slug(text)",
        "bursar.set_tenant_status(uuid,text)",
    )

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT p.oid::regprocedure::text
            FROM pg_proc AS p
            WHERE p.pronamespace = 'bursar'::regnamespace
              AND has_function_privilege('bursar_client', p.oid, 'EXECUTE')
                  IS DISTINCT FROM (
                      p.proowner = 'bursar_runtime'::regrole
                      AND p.prorettype <> 'trigger'::regtype
                  )
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT p.oid::regprocedure::text, p.proowner::regrole
            FROM pg_proc AS p
            WHERE p.pronamespace = 'bursar'::regnamespace
              AND p.prosecdef
              AND p.proowner NOT IN (
                  'bursar_runtime'::regrole,
                  'bursar_operator_runtime'::regrole,
                  'bursar_partition_runtime'::regrole
              )
            """
        )
        assert cursor.fetchall() == []

        # Only the host signup hook is a definer outside the caller RPCs.
        cursor.execute(
            """
            SELECT p.oid::regprocedure::text
            FROM pg_proc AS p
            WHERE p.pronamespace = 'bursar'::regnamespace
              AND p.prosecdef
              AND NOT has_function_privilege('bursar_client', p.oid, 'EXECUTE')
              AND NOT has_function_privilege('bursar_operator', p.oid, 'EXECUTE')
              AND p.oid <> 'bursar.provision_subject_account_on_insert()'::regprocedure
            """
        )
        assert cursor.fetchall() == []

        for signature in operator_signatures:
            cursor.execute(
                """
                SELECT
                    has_function_privilege('bursar_operator', %s, 'EXECUTE'),
                    has_function_privilege('bursar_client', %s, 'EXECUTE'),
                    has_function_privilege('bursar_runtime', %s, 'EXECUTE')
                """,
                (signature, signature, signature),
            )
            assert cursor.fetchone() == (True, False, False), signature

        cursor.execute(
            """
            SELECT p.oid::regprocedure::text
            FROM pg_proc AS p
            WHERE p.prosecdef AND p.oid IN (
                'bursar.claim_tenant_outbox_events(uuid,integer,integer,text[])'::regprocedure,
                'bursar.complete_tenant_outbox_event(uuid,bigint,uuid)'::regprocedure,
                'bursar.fail_tenant_outbox_event(uuid,bigint,uuid,text,integer,integer)'::regprocedure,
                'bursar.maybe_run_storage_maintenance(timestamptz)'::regprocedure,
                'bursar.start_plan_migration(uuid,uuid)'::regprocedure,
                'bursar.observe_billing_invoice_outcome(text,text,text)'::regprocedure,
                'bursar.check_usage_backend(text)'::regprocedure
            )
            """
        )
        assert cursor.fetchall() == []

        trigger_tenant_resolver = "bursar.resolve_active_tenant_for_trigger(text)"
        cursor.execute(
            """
            SELECT
                has_function_privilege('bursar_operator', %s, 'EXECUTE'),
                has_function_privilege('bursar_client', %s, 'EXECUTE'),
                has_function_privilege('bursar_runtime', %s, 'EXECUTE')
            """,
            (
                trigger_tenant_resolver,
                trigger_tenant_resolver,
                trigger_tenant_resolver,
            ),
        )
        assert cursor.fetchone() == (True, False, True)

        for signature in (
            "bursar.require_internal_mutation()",
            "bursar.expiry_policy_at(uuid,uuid,jsonb,timestamptz,uuid)",
            "bursar.provision_subject_account_on_insert()",
            "bursar.secure_tenant_partition(regclass)",
            "bursar.replace_subscription_entitlement_if_source(uuid,uuid,uuid,text)",
            "bursar.assign_plan(uuid,uuid,timestamptz,timestamptz,uuid,text)",
        ):
            cursor.execute(
                """
                SELECT
                    has_function_privilege('bursar_client', %s, 'EXECUTE'),
                    has_function_privilege('bursar_operator', %s, 'EXECUTE')
                """,
                (signature, signature),
            )
            assert cursor.fetchone() == (False, False), signature

        cursor.execute(
            """
            SELECT p.oid::regprocedure::text
            FROM pg_proc AS p
            JOIN pg_namespace AS n ON n.oid = p.pronamespace
            WHERE n.nspname = 'bursar'
              AND has_function_privilege('public', p.oid, 'EXECUTE')
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT granted_role.rolname, member_role.rolname
            FROM pg_auth_members AS membership
            JOIN pg_roles AS granted_role
              ON granted_role.oid = membership.roleid
            JOIN pg_roles AS member_role
              ON member_role.oid = membership.member
            WHERE granted_role.rolname IN (
                'bursar_runtime',
                'bursar_operator_runtime',
                'bursar_partition_runtime',
                'bursar_client',
                'bursar_operator'
            )
              AND member_role.rolname <> current_user
              AND (
                  granted_role.rolname NOT IN ('bursar_client', 'bursar_operator')
                  OR NOT member_role.rolcanlogin
                  OR member_role.rolsuper
                  OR member_role.rolcreatedb
                  OR member_role.rolcreaterole
                  OR member_role.rolreplication
                  OR member_role.rolbypassrls
                  OR membership.admin_option
                  OR membership.inherit_option
                  OR NOT membership.set_option
                  OR pg_has_role(
                      member_role.oid,
                      current_user::regrole::oid,
                      'MEMBER'
                  )
              )
            ORDER BY 1, 2
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT member_role.rolname
            FROM pg_auth_members AS membership
            JOIN pg_roles AS granted_role
              ON granted_role.oid = membership.roleid
            JOIN pg_roles AS member_role
              ON member_role.oid = membership.member
            WHERE granted_role.rolname IN ('bursar_client', 'bursar_operator')
              AND member_role.rolname <> current_user
            GROUP BY member_role.rolname
            HAVING count(*) > 1
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT c.relname, r.rolname
            FROM pg_class c CROSS JOIN pg_roles r
            WHERE c.relnamespace = 'bursar'::regnamespace AND c.relkind IN ('r', 'p')
              AND (r.rolname IN ('bursar_client', 'bursar_operator')
                   OR (c.relispartition AND r.rolname IN ('bursar_runtime', 'bursar_operator_runtime')))
              AND (has_any_column_privilege(r.oid, c.oid, 'UPDATE')
                   OR has_table_privilege(r.oid, c.oid, 'SELECT, INSERT, DELETE, TRUNCATE')
                   OR (c.relispartition AND has_any_column_privilege(r.oid, c.oid, 'SELECT')))
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT r.rolname, c.relname, a.attname
            FROM pg_class c JOIN pg_attribute a ON c.oid = a.attrelid CROSS JOIN pg_roles r
            WHERE c.relnamespace = 'bursar'::regnamespace AND c.relkind IN ('r', 'p')
              AND a.attnum > 0 AND NOT a.attisdropped
              AND (r.rolname IN ('bursar_client', 'bursar_operator')
                   OR (c.relispartition AND r.rolname IN ('bursar_runtime', 'bursar_operator_runtime')))
              AND has_column_privilege(r.oid, c.oid, a.attnum, 'INSERT')
            ORDER BY a.attnum
            """
        )
        assert cursor.fetchall() == [
            ("bursar_client", "credit_plan_migrations", "from_plan_id"),
            ("bursar_client", "credit_plan_migrations", "to_plan_id"),
        ]

        cursor.execute(
            """
            SELECT c.relname, r.rolname
            FROM pg_class c CROSS JOIN pg_roles r
            WHERE c.relnamespace = 'bursar'::regnamespace AND c.relkind = 'S'
              AND r.rolname IN ('bursar_runtime', 'bursar_operator_runtime', 'bursar_partition_runtime',
                                'bursar_client', 'bursar_operator')
              AND has_sequence_privilege(r.oid, c.oid, 'USAGE, SELECT, UPDATE')
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT table_info.relname
            FROM pg_class AS table_info
            JOIN pg_namespace AS namespace_info
              ON namespace_info.oid = table_info.relnamespace
            WHERE namespace_info.nspname = 'bursar'
              AND table_info.relkind IN ('r', 'p')
              AND (
                  NOT table_info.relrowsecurity
                  OR (
                      NOT table_info.relforcerowsecurity
                      AND (
                          table_info.relname = 'tenants'
                          OR EXISTS (
                              SELECT 1
                              FROM pg_attribute AS attribute_info
                              WHERE attribute_info.attrelid = table_info.oid
                                AND attribute_info.attname = 'tenant_id'
                                AND NOT attribute_info.attisdropped
                          )
                      )
                  )
              )
            ORDER BY table_info.relname
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT function_info.oid::regprocedure::text
            FROM pg_proc AS function_info
            JOIN pg_namespace AS namespace_info
              ON namespace_info.oid = function_info.pronamespace
            WHERE namespace_info.nspname = 'bursar'
              AND function_info.prosecdef
              AND NOT coalesce(
                  function_info.proconfig,
                  ARRAY[]::text[]
              ) @> ARRAY['search_path=""']
            ORDER BY 1
            """
        )
        assert cursor.fetchall() == []


def test_sdk_read_projections_are_narrow_and_read_only(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT p.proname
            FROM pg_proc p
            WHERE p.pronamespace = 'bursar'::regnamespace
              AND p.prosecdef AND p.provolatile = 's'
              AND has_function_privilege('bursar_client', p.oid, 'EXECUTE')
            ORDER BY p.proname
            """
        )
        assert cursor.fetchall() == [
            ("checkout_session_matches",),
            ("get_checkout_intent",),
            ("resolve_catalog_offer",),
            ("resolve_catalog_topup",),
        ]
        cursor.execute(
            """
            SELECT c.relname, r.rolname
            FROM pg_class c CROSS JOIN pg_roles r
            WHERE c.relnamespace = 'bursar'::regnamespace AND c.relkind = 'v'
              AND r.rolname IN ('bursar_client', 'bursar_operator')
              AND (has_any_column_privilege(r.oid, c.oid, 'INSERT, UPDATE')
                   OR has_table_privilege(r.oid, c.oid, 'DELETE'))
            """
        )
        assert cursor.fetchall() == []
        cursor.execute(
            """
            SELECT c.relname, array_agg(a.attname::text ORDER BY a.attnum)
            FROM pg_class c JOIN pg_attribute a ON c.oid = a.attrelid
            WHERE c.relnamespace = 'bursar'::regnamespace AND c.relkind = 'v'
              AND a.attnum > 0 AND NOT a.attisdropped
            GROUP BY c.relname
            """
        )
        assert dict(cursor.fetchall()) == {
            "bound_tenant": ["id", "slug", "provider_environment", "available_usage_backend"],
            "catalog_history": "tenant_id id revision_no label status created_at source_document".split(),
            "catalog_offer_context": (
                "offer_id catalog_revision_id offer_key plan_id plan_key billing_unit billing_count cycle_grant_amount"
            ).split(),
            "outbox_stats": (
                "tenant_id pending_count processing_count delivered_count dead_letter_count oldest_pending_at"
            ).split(),
            "subscription_details": (
                "id subject_id provider provider_subscription_id provider_customer_id offer_id catalog_revision_id "
                "status current_period_start current_period_end trial_end cancel_at cancel_at_period_end ended_at "
                "grace_ends_at grace_expired_at provider_updated_at metadata created_at"
            ).split(),
        }
        cursor.execute(
            """
            SELECT c.relname, array_agg(a.attname::text ORDER BY a.attnum)
            FROM pg_class c JOIN pg_attribute a ON c.oid = a.attrelid
            WHERE c.relnamespace = 'bursar'::regnamespace AND c.relkind IN ('r', 'p')
              AND a.attnum > 0 AND NOT a.attisdropped
              AND has_column_privilege('bursar_operator', c.oid, a.attnum, 'SELECT')
            GROUP BY c.relname
            """
        )
        assert dict(cursor.fetchall()) == {
            "event_outbox": (
                "tenant_id id topic aggregate_type aggregate_id payload_version status "
                "attempt_count last_error created_at updated_at"
            ).split()
        }


def test_client_column_grants_always_require_validated_tenant_rls(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT t.relname
            FROM pg_class t
            LEFT JOIN pg_policy p ON p.polrelid = t.oid
              AND (0 = ANY(p.polroles) OR 'bursar_client'::regrole = ANY(p.polroles))
            WHERE t.relnamespace = 'bursar'::regnamespace AND t.relkind IN ('r', 'p')
              AND has_any_column_privilege('bursar_client', t.oid, 'SELECT')
            GROUP BY t.oid, t.relname
            HAVING NOT (t.relrowsecurity AND t.relforcerowsecurity) OR count(p.oid) <> 1
                OR NOT bool_and(
                    p.polcmd IN ('*', 'r') AND 'bursar_client'::regrole = ANY(p.polroles)
                    AND pg_get_expr(p.polqual, p.polrelid) LIKE '%require_tenant_id()%'
                )
            """
        )
        assert cursor.fetchall() == []


def test_tenant_access_uses_one_validated_policy_per_parent(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT t.relname
            FROM pg_class t
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attname = 'tenant_id'
            LEFT JOIN pg_policy p ON p.polrelid = t.oid
              AND (0 = ANY(p.polroles) OR 'bursar_runtime'::regrole = ANY(p.polroles))
            WHERE t.relnamespace = 'bursar'::regnamespace AND t.relkind IN ('r', 'p')
              AND NOT t.relispartition AND t.relname <> 'usage_backend_cutover_items'
            GROUP BY t.relname
            HAVING count(p.oid) <> 1 OR NOT bool_and(
                p.polroles <@ ARRAY['bursar_runtime'::regrole::oid, 'bursar_client'::regrole::oid]
                AND pg_get_expr(coalesce(p.polqual, p.polwithcheck), p.polrelid) LIKE '%require_tenant_id()%'
                AND ((p.polcmd = '*' AND p.polwithcheck IS NULL)
                     OR (p.polcmd = 'a' AND t.relname = 'usage_rollup_contributions'))
            )
            """
        )
        assert cursor.fetchall() == []


def test_runtime_roles_cannot_reassign_tenants_or_rewrite_projections(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT t.relname, r.rolname, a.attname
            FROM pg_class t
            JOIN pg_attribute a ON a.attrelid = t.oid AND NOT a.attisdropped
            CROSS JOIN pg_roles r
            WHERE t.relnamespace = 'bursar'::regnamespace AND t.relkind IN ('r', 'p')
              AND r.rolname IN ('bursar_runtime', 'bursar_operator_runtime', 'bursar_client', 'bursar_operator')
              AND (a.attname = 'tenant_id'
                   OR (t.relname = 'tenants' AND a.attname IN ('id', 'slug', 'provider_environment')))
              AND has_column_privilege(r.oid, t.oid, a.attnum, 'UPDATE')
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT t.relname, r.rolname
            FROM pg_class t CROSS JOIN pg_roles r
            WHERE t.relnamespace = 'bursar'::regnamespace AND t.relkind IN ('r', 'p')
              AND r.rolname IN ('bursar_runtime', 'bursar_operator_runtime')
              AND ((starts_with(t.relname, 'catalog_') AND t.relname NOT IN (
                      'catalog_revisions', 'catalog_activation_history'
                   )) OR t.relname IN (
                       'grant_program_events', 'grant_award_executions', 'credit_lot_source_restorations',
                       'billing_credit_grants'
                   ))
              AND (has_any_column_privilege(r.oid, t.oid, 'UPDATE') OR has_table_privilege(r.oid, t.oid, 'DELETE'))
            """
        )
        assert cursor.fetchall() == []


def test_every_tenant_relationship_preserves_tenant_identity(pg_database_url: str) -> None:
    """Check even optional relationships and keys whose tenant column comes last."""
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT fk.conrelid::regclass, fk.conname
            FROM pg_constraint fk
            JOIN pg_attribute parent ON parent.attrelid = fk.confrelid
              AND parent.attname = CASE WHEN fk.confrelid = 'bursar.tenants'::regclass THEN 'id' ELSE 'tenant_id' END
            LEFT JOIN pg_attribute child ON child.attrelid = fk.conrelid AND child.attname = 'tenant_id'
            WHERE fk.connamespace = 'bursar'::regnamespace AND fk.contype = 'f'
              AND (NOT fk.convalidated OR fk.confupdtype NOT IN ('a', 'r')
                   OR fk.confkey[array_position(fk.conkey, child.attnum)] IS DISTINCT FROM parent.attnum)
            """
        )
        assert cursor.fetchall() == []


def test_schema_and_public_rpc_comments_are_present(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT obj_description('bursar'::regnamespace, 'pg_namespace')")
        schema_comment = cursor.fetchone()
        assert schema_comment is not None
        assert schema_comment[0]

        cursor.execute(
            """
            SELECT c.relname
            FROM pg_class AS c
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = 'bursar'
              AND c.relkind IN ('r', 'p', 'v')
              AND c.relname <> 'schema_migrations'
              AND obj_description(c.oid, 'pg_class') IS NULL
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT p.oid::regprocedure::text
            FROM pg_proc AS p
            JOIN pg_namespace AS n ON n.oid = p.pronamespace
            WHERE n.nspname = 'bursar'
              AND (
                  has_function_privilege('bursar_client', p.oid, 'EXECUTE')
                  OR has_function_privilege(
                      'bursar_operator',
                      p.oid,
                      'EXECUTE'
                  )
              )
              AND obj_description(p.oid, 'pg_proc') IS NULL
            ORDER BY 1
            """
        )
        assert cursor.fetchall() == []


def test_relational_keys_have_supporting_indexes(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT table_info.relname
            FROM pg_class AS table_info
            JOIN pg_namespace AS namespace_info
              ON namespace_info.oid = table_info.relnamespace
            WHERE namespace_info.nspname = 'bursar'
              AND table_info.relkind IN ('r', 'p')
              AND NOT table_info.relispartition
              AND NOT EXISTS (
                  SELECT 1
                  FROM pg_constraint AS constraint_info
                  WHERE constraint_info.conrelid = table_info.oid
                    AND constraint_info.contype = 'p'
              )
            ORDER BY table_info.relname
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT
                constraint_info.conrelid::regclass::text,
                constraint_info.conname
            FROM pg_constraint AS constraint_info
            WHERE constraint_info.contype = 'f'
              AND constraint_info.connamespace = 'bursar'::regnamespace
              AND NOT EXISTS (
                  SELECT 1
                  FROM pg_index AS index_info
                  WHERE index_info.indrelid = constraint_info.conrelid
                    AND index_info.indisvalid
                    AND (
                        index_info.indpred IS NULL OR EXISTS (
                            SELECT 1 FROM pg_attribute AS attribute
                            WHERE attribute.attrelid = constraint_info.conrelid
                              AND attribute.attnum = ANY(constraint_info.conkey)
                              AND pg_get_expr(index_info.indpred, index_info.indrelid)
                                  = format('(%I IS NOT NULL)', attribute.attname)
                        )
                    )
                    AND (
                        -- A unique prefix already resolves at most one child,
                        -- e.g. (tenant_id, payment_id) for a subject-qualified FK.
                        (index_info.indisunique AND index_info.indnkeyatts < cardinality(constraint_info.conkey)
                         AND index_info.indkey[0:index_info.indnkeyatts - 1]
                             = constraint_info.conkey[1:index_info.indnkeyatts])
                        OR (index_info.indnkeyatts >= cardinality(constraint_info.conkey)
                            AND index_info.indkey[0:cardinality(constraint_info.conkey) - 1]
                                = constraint_info.conkey)
                    )
              )
            ORDER BY 1, 2
            """
        )
        assert cursor.fetchall() == []


def test_tenant_ownership_has_a_nonnullable_foreign_key_path(pg_database_url: str) -> None:
    """Dependent rows inherit tenant existence from their required parent."""
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            WITH RECURSIVE tenant_tables AS (
                SELECT c.oid, a.attnum
                FROM pg_class c
                JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'tenant_id'
                WHERE c.relnamespace = 'bursar'::regnamespace
                  AND c.relkind IN ('r', 'p') AND NOT c.relispartition
            ), owned(relid, tenant_col) AS (
                SELECT attrelid, attnum FROM pg_attribute
                WHERE attrelid = 'bursar.tenants'::regclass AND attname = 'id'
                UNION
                SELECT child.oid, child.attnum
                FROM owned parent
                JOIN pg_constraint fk ON fk.confrelid = parent.relid AND fk.contype = 'f'
                JOIN tenant_tables child ON child.oid = fk.conrelid
                WHERE fk.convalidated
                  AND fk.confkey[array_position(fk.conkey, child.attnum)] = parent.tenant_col
                  AND NOT EXISTS (
                      SELECT FROM pg_attribute a WHERE a.attrelid = child.oid
                      AND a.attnum = ANY(fk.conkey) AND NOT a.attnotnull
                  )
            )
            SELECT oid::regclass FROM tenant_tables WHERE oid NOT IN (SELECT relid FROM owned)
            """
        )
        assert cursor.fetchall() == []


def test_nonunique_indexes_are_not_covered_by_another_index(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                smaller.indexrelid::regclass::text,
                covering.indexrelid::regclass::text
            FROM pg_index AS smaller
            JOIN pg_class AS smaller_class
              ON smaller_class.oid = smaller.indexrelid
            JOIN pg_index AS covering
              ON covering.indrelid = smaller.indrelid
             AND covering.indexrelid <> smaller.indexrelid
            JOIN pg_class AS covering_class
              ON covering_class.oid = covering.indexrelid
            WHERE smaller_class.relnamespace = 'bursar'::regnamespace
              AND NOT smaller.indisunique
              AND smaller.indisvalid
              AND covering.indisvalid
              AND smaller_class.relam = covering_class.relam
              AND smaller.indnkeyatts <= covering.indnkeyatts
              AND (
                  regexp_split_to_array(trim(smaller.indkey::text), ' +')
              )[1:smaller.indnkeyatts]
                  = (
                      regexp_split_to_array(
                          trim(covering.indkey::text),
                          ' +'
                      )
                  )[1:smaller.indnkeyatts]
              AND pg_get_expr(smaller.indpred, smaller.indrelid)
                  IS NOT DISTINCT FROM
                  pg_get_expr(covering.indpred, covering.indrelid)
              AND pg_get_expr(smaller.indexprs, smaller.indrelid)
                  IS NOT DISTINCT FROM
                  pg_get_expr(covering.indexprs, covering.indrelid)
            ORDER BY 1, 2
            """
        )
        assert cursor.fetchall() == []


def test_optional_catalog_references_require_a_revision(pg_database_url: str) -> None:
    from tests.conftest import TEST_TENANT_ID

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute("SELECT id, bursar.account_for_subject(id) FROM (SELECT gen_random_uuid() AS id) AS subject")
        owner_ids = cursor.fetchone()
        assert owner_ids is not None
        subject_id, account_id = owner_ids
        for table, insert, owner in (
            (
                "credit_usage_charges",
                "INSERT INTO bursar.credit_usage_charges "
                "(account_id, operation, requested, charged, zero_charge_balance, plan_id, "
                "idempotency_key, request_digest) "
                "VALUES (%s, 'test', 0, 0, 0, gen_random_uuid(), 'incomplete-plan', decode(repeat('00', 32), 'hex'))",
                account_id,
            ),
            (
                "billing_auto_recharge_profiles",
                "INSERT INTO bursar.billing_auto_recharge_profiles (subject_id, topup_id) "
                "VALUES (%s, gen_random_uuid())",
                subject_id,
            ),
        ):
            cursor.execute("SAVEPOINT incomplete_reference")
            with pytest.raises(psycopg2.errors.CheckViolation) as error:
                cursor.execute(insert, (owner,))
            assert error.value.diag.table_name == table
            cursor.execute("ROLLBACK TO SAVEPOINT incomplete_reference")


def test_database_generated_ids_are_uuid_v7(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                substring(generated.id::text, 15, 1),
                get_byte(uuid_send(generated.id), 8) >> 6,
                substr(uuid_send(generated.id), 1, 6) BETWEEN
                    substr(int8send(floor(extract(epoch FROM statement_timestamp()) * 1000)::bigint), 3)
                    AND substr(int8send(floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint), 3)
            FROM (SELECT bursar.uuid_v7() AS id) AS generated
            """
        )
        assert cursor.fetchone() == ("7", 2, True)

        cursor.execute(
            """
            SELECT table_info.relname, attribute_info.attname
            FROM pg_class AS table_info
            JOIN pg_namespace AS namespace_info
              ON namespace_info.oid = table_info.relnamespace
            JOIN pg_attribute AS attribute_info
              ON attribute_info.attrelid = table_info.oid
            JOIN pg_attrdef AS default_info
              ON default_info.adrelid = table_info.oid
             AND default_info.adnum = attribute_info.attnum
            WHERE namespace_info.nspname = 'bursar'
              AND attribute_info.atttypid = 'uuid'::regtype
              AND pg_get_expr(default_info.adbin, default_info.adrelid)
                  = 'gen_random_uuid()'::text
            ORDER BY 1, 2
            """
        )
        assert cursor.fetchall() == []


def test_exact_credit_and_finite_temporal_table_boundaries(
    pg_database_url: str,
) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT table_info.relname, attribute_info.attname
            FROM pg_class AS table_info
            JOIN pg_namespace AS namespace_info
              ON namespace_info.oid = table_info.relnamespace
            JOIN pg_attribute AS attribute_info
              ON attribute_info.attrelid = table_info.oid
            WHERE namespace_info.nspname = 'bursar'
              AND table_info.relkind IN ('r', 'p')
              AND NOT table_info.relispartition
              AND attribute_info.attnum > 0
              AND NOT attribute_info.attisdropped
              AND attribute_info.atttypid = 'numeric'::regtype
            ORDER BY 1, 2
            """
        )
        assert cursor.fetchall() == []

        cursor.execute(
            """
            SELECT count(*)
            FROM pg_class AS table_info
            JOIN pg_namespace AS namespace_info
              ON namespace_info.oid = table_info.relnamespace
            JOIN pg_attribute AS attribute_info
              ON attribute_info.attrelid = table_info.oid
            WHERE namespace_info.nspname = 'bursar'
              AND table_info.relkind IN ('r', 'p')
              AND NOT table_info.relispartition
              AND attribute_info.attnum > 0
              AND NOT attribute_info.attisdropped
              AND attribute_info.atttypid = 'bursar.credit_numeric'::regtype
            """
        )
        credit_columns = cursor.fetchone()
        assert credit_columns is not None
        assert credit_columns[0] > 0

        cursor.execute("SELECT %s::numeric::bursar.credit_total", ("100000000000000.000001",))
        assert cursor.fetchone() == (Decimal("100000000000000.000001"),)
        for value in ("-0.000001", "1.0000001", "NaN", "Infinity", "-Infinity"):
            cursor.execute("SAVEPOINT invalid_credit_total")
            with pytest.raises(psycopg2.errors.CheckViolation):
                cursor.execute("SELECT %s::numeric::bursar.credit_total", (value,))
            cursor.execute("ROLLBACK TO SAVEPOINT invalid_credit_total")
            cursor.execute("RELEASE SAVEPOINT invalid_credit_total")

        for value in (
            "1.0000001",
            "100000000000000",
            "NaN",
            "Infinity",
            "-Infinity",
        ):
            cursor.execute("SAVEPOINT invalid_credit_numeric")
            with pytest.raises(psycopg2.errors.CheckViolation):
                cursor.execute(
                    "SELECT %s::numeric::bursar.credit_numeric",
                    (value,),
                )
            cursor.execute("ROLLBACK TO SAVEPOINT invalid_credit_numeric")
            cursor.execute("RELEASE SAVEPOINT invalid_credit_numeric")

        cursor.execute(
            """
            SELECT
                table_info.relname,
                attribute_info.attname
            FROM pg_class AS table_info
            JOIN pg_namespace AS namespace_info
              ON namespace_info.oid = table_info.relnamespace
            JOIN pg_attribute AS attribute_info
              ON attribute_info.attrelid = table_info.oid
            WHERE namespace_info.nspname = 'bursar'
              AND table_info.relkind IN ('r', 'p')
              AND NOT table_info.relispartition
              AND attribute_info.attnum > 0
              AND NOT attribute_info.attisdropped
              AND attribute_info.atttypid IN (
                  'timestamp with time zone'::regtype,
                  'date'::regtype
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM pg_constraint AS constraint_info
                  WHERE constraint_info.conrelid = table_info.oid
                    AND constraint_info.contype = 'c'
                    AND constraint_info.conkey @>
                        ARRAY[attribute_info.attnum]::smallint[]
                    AND pg_get_constraintdef(constraint_info.oid) LIKE
                        '%%isfinite(' || quote_ident(attribute_info.attname) || ')%%'
              )
            ORDER BY 1, 2
            """
        )
        assert cursor.fetchall() == []

        for value in ("infinity", "-infinity"):
            cursor.execute("SAVEPOINT invalid_migration_timestamp")
            with pytest.raises(psycopg2.errors.CheckViolation):
                cursor.execute(
                    """
                    UPDATE bursar.schema_migrations
                    SET applied_at = %s::timestamptz
                    WHERE version = (
                        SELECT min(version) FROM bursar.schema_migrations
                    )
                    """,
                    (value,),
                )
            cursor.execute("ROLLBACK TO SAVEPOINT invalid_migration_timestamp")
            cursor.execute("RELEASE SAVEPOINT invalid_migration_timestamp")


def test_projected_catalog_arrays_are_canonical_at_the_table_boundary(
    pg_database_url: str,
) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                bursar.is_canonical_identifier_array(ARRAY['chat', 'image']),
                bursar.is_canonical_identifier_array(ARRAY['chat', NULL]),
                bursar.is_canonical_identifier_array(ARRAY['chat', 'chat']),
                bursar.is_canonical_identifier_array(
                    '[0:1]={chat,image}'::text[]
                ),
                bursar.is_canonical_threshold_array(ARRAY[50, 100]),
                bursar.is_canonical_threshold_array(ARRAY[50, NULL]),
                bursar.is_canonical_threshold_array(ARRAY[50, 50]),
                bursar.is_canonical_threshold_array(ARRAY[100, 50])
            """
        )
        assert cursor.fetchone() == (
            True,
            False,
            False,
            False,
            True,
            False,
            False,
            False,
        )

        cursor.execute(
            """
            SELECT table_name, column_name
            FROM (
                VALUES
                    ('catalog_plans', 'allowed_operations',
                     'is_canonical_identifier_array'),
                    ('catalog_plan_quotas', 'emit_at_percent',
                     'is_canonical_threshold_array'),
                    ('catalog_auto_recharge_policies', 'eligible_topup_keys',
                     'is_canonical_identifier_array')
            ) AS expected(table_name, column_name, helper_name)
            WHERE NOT EXISTS (
                SELECT 1
                FROM pg_constraint AS constraint_info
                JOIN pg_class AS table_info
                  ON table_info.oid = constraint_info.conrelid
                JOIN pg_attribute AS attribute_info
                  ON attribute_info.attrelid = table_info.oid
                 AND attribute_info.attname = expected.column_name
                WHERE table_info.relnamespace = 'bursar'::regnamespace
                  AND table_info.relname = expected.table_name
                  AND constraint_info.contype = 'c'
                  AND constraint_info.conkey @>
                      ARRAY[attribute_info.attnum]::smallint[]
                  AND pg_get_constraintdef(constraint_info.oid)
                      LIKE '%%' || expected.helper_name || '%%'
            )
            ORDER BY 1, 2
            """
        )
        assert cursor.fetchall() == []


def test_internal_history_ids_use_bigint_identity(pg_database_url: str) -> None:
    table_names = [
        "billing_subscription_changes",
        "billing_subscription_conflicts",
        "credit_lot_allocations",
        "credit_lot_source_allocations",
        "plan_assignment_changes",
    ]

    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                table_name,
                data_type,
                is_identity,
                identity_generation
            FROM information_schema.columns
            WHERE table_schema = 'bursar'
              AND column_name = 'id'
              AND table_name = ANY(%s)
            ORDER BY table_name
            """,
            (table_names,),
        )
        assert cursor.fetchall() == [(table_name, "bigint", "YES", "ALWAYS") for table_name in table_names]


def test_catalog_publication_accepts_flat_pricing_without_measures(pg_database_url: str) -> None:
    from psycopg2.extras import Json

    from tests.conftest import TEST_TENANT_ID

    document = {
        "version": 1,
        "credits": {},
        "pricing": {
            "operations": {"export": {}},
            "rate_cards": {
                "standard": {
                    "operations": {
                        "export": {"unmatched": {"action": "charge", "charge": {"type": "flat", "amount": "2"}}}
                    }
                }
            },
        },
    }
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cursor.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        cursor.execute("SELECT bursar.publish_and_activate_catalog(1, %s)", (Json(document),))
        cursor.execute("SELECT source_document FROM bursar.active_catalog_revision()")
        assert cursor.fetchone() == (document,)


def test_claim_keeps_the_financial_document_that_can_fund_a_cycle(pg_database_url: str) -> None:
    from psycopg2.extras import Json

    from tests.conftest import TEST_TENANT_ID

    invoice = {"invoice": {"providerInvoiceId": "invoice-98"}}
    payment = {"payment": {"providerPaymentId": "payment-34", "purpose": "subscription"}}
    noncycle = {"subscription": {"cyclePayment": False}}
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s::uuid, 'test')", (TEST_TENANT_ID,))
        for index, (provider, event_type, envelope, expected) in enumerate(
            [
                ("stripe", "invoice.paid", invoice, "invoice:invoice-98"),
                ("stripe", "invoice.paid", invoice | noncycle, None),
                ("stripe", "payment.succeeded", payment, None),
                ("dodo", "payment.succeeded", payment, "payment:payment-34"),
                ("dodo", "payment.succeeded", payment | noncycle, None),
                ("dodo", "invoice.paid", invoice, None),
                ("dodo", "subscription.renewed", {}, None),
                ("custom", "subscription.renewed", {}, "event:cycle-evidence-7"),
            ]
        ):
            cursor.execute(
                "SELECT result, event_id FROM bursar.claim_billing_event(%s, %s, %s, %s)",
                (provider, f"cycle-evidence-{index}", event_type, Json(envelope)),
            )
            claim = cursor.fetchone()
            assert claim is not None and claim[0] == "claimed"
            cursor.execute("SELECT cycle_reference FROM bursar.billing_events WHERE id = %s", (claim[1],))
            assert cursor.fetchone() == (expected,)
        connection.rollback()


def test_signup_grant_policy_is_enforced_by_catalog_table(pg_database_url: str) -> None:
    from psycopg2.extras import Json

    from bursar.config import canonical_bursar_config_dict
    from tests.conftest import TEST_TENANT_ID

    document = canonical_bursar_config_dict(
        {
            "version": 1,
            "credits": {
                "default_bucket": "default",
                "buckets": {"default": {"priority": 1}},
                "grant_programs": {
                    "signup": {
                        "trigger": "account_created",
                        "awards": [{"amount": "5", "bucket": "default"}],
                    }
                },
            },
        }
    )
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cursor.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        for scope, maximum in (("event", 1), ("subject", 2)):
            program = document["credits"]["grant_programs"]["signup"]
            program["idempotency_scope"] = scope
            program["max_awards_per_subject"] = maximum
            cursor.execute("SAVEPOINT invalid_signup")
            with pytest.raises(psycopg2.errors.InvalidParameterValue, match="invalid_catalog"):
                cursor.execute(
                    "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, NULL, false)",
                    (Json(document),),
                )
            cursor.execute("ROLLBACK TO SAVEPOINT invalid_signup")
        program["idempotency_scope"] = "subject"
        program["max_awards_per_subject"] = 1
        cursor.execute(
            "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, NULL, false)",
            (Json(document),),
        )
        revision = cursor.fetchone()
        assert revision is not None
        revision_id = revision[0]
        for scope, maximum in (("event", 1), ("subject", 2)):
            cursor.execute("SAVEPOINT invalid_signup_columns")
            with pytest.raises(psycopg2.errors.CheckViolation) as error:
                cursor.execute(
                    "INSERT INTO bursar.catalog_grant_programs "
                    "(catalog_revision_id, program_key, trigger_type, availability, eligibility, "
                    "max_awards_per_subject, idempotency_scope) "
                    "SELECT catalog_revision_id, 'constraint_probe', trigger_type, availability, eligibility, "
                    "%s, %s FROM bursar.catalog_grant_programs "
                    "WHERE catalog_revision_id = %s AND program_key = 'signup'",
                    (maximum, scope, revision_id),
                )
            assert error.value.diag.constraint_name == "catalog_grant_programs_signup_policy_check"
            cursor.execute("ROLLBACK TO SAVEPOINT invalid_signup_columns")
        program["trigger"] = "referral_completed"
        program["idempotency_scope"] = "event"
        program["max_awards_per_subject"] = 2
        cursor.execute(
            "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, NULL, false)",
            (Json(document),),
        )
        assert cursor.fetchone() is not None
        connection.rollback()


def test_rate_card_inheritance_preserves_host_constraint_timing(pg_database_url: str) -> None:
    from psycopg2.extras import Json

    from tests.conftest import TEST_TENANT_ID

    cards = {"a": {"extends": "z"}, "z": {}}
    document = {"version": 1, "pricing": {"operations": {"export": {}}, "rate_cards": cards}}
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        # A parent written later in this host transaction must remain valid.
        cursor.execute("CREATE TEMP TABLE parent (id int PRIMARY KEY)")
        cursor.execute("CREATE TEMP TABLE child (id int REFERENCES parent DEFERRABLE INITIALLY DEFERRED)")
        cursor.execute("INSERT INTO child VALUES (1)")
        cursor.execute("SELECT status FROM bursar.publish_and_activate_catalog(1, %s)", (Json(document),))
        assert cursor.fetchone() == ("active",)
        cursor.execute("INSERT INTO parent VALUES (1)")

        for invalid_card, message in (
            ({"extends": "a"}, "inheritance cycle"),
            ({"extends": "missing"}, "unknown parent rate card"),
            ({"operations": {"missing": {"unmatched": {"action": "reject"}}}}, "unknown operation"),
        ):
            cards["z"] = invalid_card
            cursor.execute("SAVEPOINT invalid_card")
            with pytest.raises(psycopg2.errors.InvalidParameterValue, match=message):
                cursor.execute("SELECT bursar.publish_and_activate_catalog(1, %s)", (Json(document),))
            cursor.execute("ROLLBACK TO SAVEPOINT invalid_card")
        cursor.execute("SELECT revision_no, status FROM bursar.catalog_revisions")
        assert cursor.fetchall() == [(1, "active")]


def test_entitlement_defaults_come_from_the_validated_definition(pg_database_url: str) -> None:
    from psycopg2.extras import Json

    from tests.conftest import TEST_TENANT_ID

    feature = {"type": "integer", "minimum": 2, "default": 1}
    document = {"version": 1, "entitlements": {"features": {"seats": feature}}}
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute("SAVEPOINT invalid_feature")
        with pytest.raises(psycopg2.errors.InvalidParameterValue, match="invalid_catalog"):
            cursor.execute("SELECT bursar.publish_and_activate_catalog(1, %s)", (Json(document),))
        cursor.execute("ROLLBACK TO SAVEPOINT invalid_feature")
        feature["default"] = 3
        cursor.execute("SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s)", (Json(document),))
        revision = cursor.fetchone()
        assert revision is not None
        cursor.execute(
            "SELECT value_type, default_value FROM bursar.catalog_entitlement_features "
            "WHERE catalog_revision_id = %s AND feature_key = 'seats'",
            (revision[0],),
        )
        assert cursor.fetchone() == ("integer", 3)


def test_pricing_references_are_revision_local_and_admission_overrides_survive(pg_database_url: str) -> None:
    from uuid import uuid4

    from psycopg2.extras import Json

    from tests.conftest import TEST_TENANT_ID

    subject = str(uuid4())
    overrides = {"export": {"max_in_flight": 2}}
    policy = {"max_in_flight": 5, "operations": overrides}
    plan = {
        "display_name": "Pro",
        "rate_card": "base",
        "admission_policy": "cap",
        "allowed_operations": ["export", "read"],
    }
    document = {
        "version": 1,
        "pricing": {"operations": {"export": {}, "read": {}}, "rate_cards": {"base": {}}},
        "admission": {"policies": {"cap": policy}},
        "plans": {"pro": plan},
    }
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute("SELECT bursar.publish_and_activate_catalog(1, %s)", (Json(document),))
        cursor.execute("SELECT bursar.set_subject_plan(%s, 'pro')", (subject,))
        cursor.execute(
            "SELECT admission_max_in_flight, operation_admission FROM bursar.get_subject_plan(%s)", (subject,)
        )
        assert cursor.fetchone() == (5, overrides)
        # Exercise both the per-operation override and the shared policy cap.
        for index, operation in enumerate(("export", "export", "export", "read", "read", "read", "read")):
            cursor.execute(
                "SELECT error_code FROM bursar.create_lease_for_operation(%s, %s, 0, %s)",
                (subject, operation, f"admission-{index}"),
            )
            expected = "max_concurrent_reached" if index in (2, 6) else None
            assert cursor.fetchone() == (expected,)

        quota = {
            "operation": "export",
            "measure": "missing",
            "limit": "10",
            "window": {"type": "calendar", "unit": "day"},
            "enforcement": "block",
        }
        for change, message in (
            ({"pricing": {"operations": {"export": {}}}}, "unknown rate card"),
            ({"pricing": {"operations": {"read": {}}}}, "admission policy references an unknown operation"),
            ({"plans": {"pro": plan | {"allowed_operations": ["missing"]}}}, "unknown allowed operation"),
            ({"plans": {"pro": plan | {"quotas": {"daily": quota}}}}, "unknown operation measure"),
            ({"pricing": {"operations": {"x" * 256: {}}}}, "invalid operation key"),
            ({"pricing": {"operations": {"export": {}}, "rate_cards": {"x" * 256: {}}}}, "invalid rate card key"),
        ):
            cursor.execute("SAVEPOINT invalid_pricing")
            with pytest.raises(psycopg2.errors.InvalidParameterValue, match=message):
                cursor.execute("SELECT bursar.publish_and_activate_catalog(1, %s)", (Json(document | change),))
            cursor.execute("ROLLBACK TO SAVEPOINT invalid_pricing")


def test_catalog_bucket_defaults_and_calendar_expiry(pg_database_url: str) -> None:
    from psycopg2.extras import Json

    from tests.conftest import TEST_TENANT_ID

    document = {
        "version": 1,
        "credits": {
            "buckets": {
                "trial": {"priority": 1, "expiry": {"type": "after_grant", "interval": {"unit": "month"}}},
                "bonus": {
                    "priority": 2,
                    "expiry": {"type": "end_of_window", "window": {"type": "calendar", "unit": "month", "count": 3}},
                },
                "other": {"priority": 3},
            },
        },
    }
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute("SELECT bursar.publish_and_activate_catalog(1, %s)", (Json(document),))
        cursor.execute(
            """
            SELECT bucket_key, is_default, bursar.expiry_policy_at(
                gen_random_uuid(), catalog_revision_id, expiry_policy, '2024-02-29T13:00:00Z'
            ) FROM bursar.catalog_buckets ORDER BY priority
            """
        )
        assert cursor.fetchall() == [
            ("trial", False, datetime(2024, 3, 29, 13, tzinfo=UTC)),
            ("bonus", False, datetime(2024, 4, 1, tzinfo=UTC)),
            ("other", False, None),
        ]
        cursor.execute("SELECT label, expires FROM bursar.get_credit_bucket_balances(gen_random_uuid())")
        assert cursor.fetchall() == [("Trial", True), ("Bonus", True), ("Other", False)]

        for expiry in (
            {"type": "after_grant", "interval": {"unit": "month", "count": 0}},
            {"type": "end_of_window", "window": {"type": "calendar", "unit": "day", "timezone": "Bad/Zone"}},
            {"type": "fixed_at", "at": "infinity"},
        ):
            bucket = {"priority": 1, "expiry": expiry}
            invalid = {"version": 1, "credits": {"buckets": {"trial": bucket}}}
            cursor.execute("SAVEPOINT invalid_expiry")
            with pytest.raises(psycopg2.errors.InvalidParameterValue):
                cursor.execute("SELECT bursar.publish_and_activate_catalog(1, %s)", (Json(invalid),))
            cursor.execute("ROLLBACK TO SAVEPOINT invalid_expiry")


def test_activation_intervals_follow_lock_order_instead_of_transaction_start(pg_database_url: str) -> None:
    from tests.conftest import TEST_TENANT_ID

    with psycopg2.connect(pg_database_url) as first, first.cursor() as early:
        early.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        with psycopg2.connect(pg_database_url) as second, second.cursor() as later:
            later.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
            later.execute("""SELECT bursar.publish_and_activate_catalog(1, '{"version":1}')""")

        # This transaction began first but publishes after the other committed.
        early.execute("""SELECT bursar.publish_and_activate_catalog(1, '{"version":1,"credits":{}}')""")
        early.execute("SELECT bursar.activate_catalog_revision(1)")
        early.execute("SELECT bursar.activate_catalog_revision(1)")
        early.execute(
            """
            SELECT r.revision_no, h.activated_at, h.deactivated_at
            FROM bursar.catalog_activation_history h
            JOIN bursar.catalog_revisions r ON r.id = h.catalog_revision_id
            ORDER BY h.id
            """
        )
        intervals = early.fetchall()
        assert [row[0] for row in intervals] == [1, 2, 1]
        assert intervals[0][2] == intervals[1][1] <= intervals[1][2] == intervals[2][1]
        assert intervals[2][2] is None


def test_concurrent_catalog_publication_assigns_one_number_per_digest(pg_database_url: str) -> None:
    from psycopg2.extras import Json

    from tests.conftest import TEST_TENANT_ID

    def publish(priority: int) -> int:
        document = {"version": 1, "credits": {"buckets": {"trial": {"priority": priority}}}}
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
            cursor.execute(
                "SELECT revision_no FROM bursar.publish_and_activate_catalog(1, %s, NULL, false)",
                (Json(document),),
            )
            result = cursor.fetchone()
            assert result is not None
            return result[0]

    with ThreadPoolExecutor(max_workers=4) as workers:
        numbers = list(workers.map(publish, (1, 2, 3, 1, 4, 2)))
    assert sorted(set(numbers)) == [1, 2, 3, 4]
    assert numbers[0] == numbers[3]
    assert numbers[1] == numbers[5]

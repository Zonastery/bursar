"""Verify fresh-install migration ledger, data preservation, and security."""

import hashlib
from uuid import uuid4

import psycopg2
import pytest

from bursar.credits.postgres import store
from bursar.errors import StoreError
from bursar.sql import _get_sql_files
from tests.conftest import TEST_TENANT_ID, _start_testcontainer
from tests.test_deferred_settlement_sql import _config, _lease, _publish

pytestmark = pytest.mark.integration


def test_fresh_install_second_run_preserves_ledger_and_security(monkeypatch, tmp_path):
    dsn, container = _start_testcontainer()
    try:
        files = _get_sql_files()
        store.run_migrations(dsn)
        with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT version, checksum FROM bursar.schema_migrations ORDER BY version")
            before = cur.fetchall()
            cur.execute("SET LOCAL ROLE bursar_operator")
            cur.execute("SELECT bursar.create_tenant(%s, 'install-test', 'Install', 'test')", (TEST_TENANT_ID,))
            cur.execute("RESET ROLE")
            cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
            cur.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
            subject = str(uuid4())
            _publish(cur, _config(False), subject)
            lease, error, _, _ = _lease(cur, subject, "before-rerun")
            assert lease and error is None
        store.run_migrations(dsn)
        with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT version, checksum FROM bursar.schema_migrations ORDER BY version")
            after = cur.fetchall()
            assert after == before == [(path.name, hashlib.sha256(path.read_bytes()).hexdigest()) for path in files]
            cur.execute("SELECT deferred_settlement, idempotency_key FROM bursar.credit_leases WHERE id = %s", (lease,))
            assert cur.fetchone() == (False, "before-rerun")
            cur.execute("""
                SELECT c.relrowsecurity, c.relforcerowsecurity,
                  has_table_privilege('bursar_client', c.oid, 'SELECT'),
                  has_table_privilege('bursar_runtime', c.oid, 'INSERT')
                FROM pg_class c WHERE c.oid = 'bursar.cancelled_charge_keys'::regclass
            """)
            assert cur.fetchone() == (True, True, False, True)
            cur.execute("""
                SELECT pg_get_userbyid(proowner),
                  has_function_privilege('bursar_client', oid, 'EXECUTE'),
                  has_function_privilege('bursar_operator', oid, 'EXECUTE'),
                  has_function_privilege('public', oid, 'EXECUTE')
                FROM pg_proc WHERE oid = 'bursar.cancel_missing_charge(uuid,text)'::regprocedure
            """)
            assert cur.fetchone() == ("bursar_runtime", True, False, False)
            cur.execute("""
                SELECT attnotnull, pg_get_expr(d.adbin, d.adrelid)
                FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                WHERE a.attrelid = 'bursar.credit_leases'::regclass AND a.attname = 'deferred_settlement'
            """)
            assert cur.fetchone() == (True, "false")
        changed = tmp_path / files[0].name
        changed.write_bytes(files[0].read_bytes() + b"\n-- drift\n")
        monkeypatch.setattr(store, "_get_sql_files", lambda: [changed, *files[1:]])
        with pytest.raises(StoreError, match="migration checksum mismatch"):
            store.run_migrations(dsn)
    finally:
        container.stop()

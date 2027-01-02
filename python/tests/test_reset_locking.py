"""The shared database reset must not invert table and ACL catalog locks."""

import time
from concurrent.futures import ThreadPoolExecutor

import psycopg2
from psycopg2.extensions import make_dsn

from tests.conftest import _reset_bursar_database


def test_reset_waits_for_table_lock_before_changing_partition_acl(pg_database_url):
    reset_dsn = make_dsn(pg_database_url, application_name="bursar-reset-lock-test")
    blocker = psycopg2.connect(pg_database_url)
    try:
        with blocker.cursor() as cursor, ThreadPoolExecutor(max_workers=1) as executor:
            cursor.execute("SET LOCAL statement_timeout = '10s'")
            cursor.execute("LOCK TABLE bursar.billing_event_payloads IN ACCESS SHARE MODE")
            reset = executor.submit(_reset_bursar_database, reset_dsn)
            deadline = time.monotonic() + 10
            try:
                observer = psycopg2.connect(pg_database_url)
                try:
                    observer.autocommit = True
                    with observer.cursor() as status:
                        while True:
                            status.execute(
                                "SELECT wait_event_type FROM pg_stat_activity WHERE application_name = %s",
                                ("bursar-reset-lock-test",),
                            )
                            row = status.fetchone()
                            if row and row[0] == "Lock":
                                break
                            if reset.done() or time.monotonic() >= deadline:
                                raise AssertionError("reset did not wait for the table lock")
                            time.sleep(0.01)
                finally:
                    observer.close()
                # Both sessions need the table and its ACL catalog row.
                cursor.execute("GRANT SELECT ON bursar.billing_event_payloads TO PUBLIC")
            finally:
                blocker.rollback()
            reset.result(timeout=10)
    finally:
        blocker.close()

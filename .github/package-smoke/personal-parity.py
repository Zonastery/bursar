"""Exercise personal billing receipts and leases across installed SDKs."""

import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import psycopg2
from bursar.credits.postgres.store import PostgresStore
from bursar.credits.service import CreditsService

if len(sys.argv) != 3:
    raise SystemExit("usage: personal-parity.py <javascript-script> <go-executable>")
user = "00000000-0000-4000-8000-000000000293"
with PostgresStore(
    os.environ["DATABASE_URL"],
    tenant_id=os.environ["BURSAR_TENANT_ID"],
    provider_environment="test",
) as store:
    service = CreditsService(store=store)
    commands = {
        "python": [
            sys.executable,
            str(Path(__file__).with_name("python-personal-parity.py")),
        ],
        "javascript": ["node", str(Path(sys.argv[1]).resolve())],
        "go": [str(Path(sys.argv[2]).resolve())],
    }
    env = dict(os.environ, PERSONAL_USER_ID=user)

    def call(language, phase, replay=False):
        subprocess.run(
            commands[language],
            check=True,
            env=dict(env, PARITY_PHASE=phase, EXPECT_REPLAY="1" if replay else "0"),
        )

    call("python", "fund")
    for language in ("javascript", "go"):
        call(language, "fund", True)
    for language in commands:
        call(language, "fund_conflict")
        call(language, "overdraw")
    assert service.get_balance(user).balance == Decimal(10)
    call("python", "debit")
    for language in ("javascript", "go"):
        call(language, "debit", True)
    for language in commands:
        call(language, "conflict")
    call("javascript", "record")
    for language in ("python", "go"):
        call(language, "record", True)
    call("go", "reserve")
    with (
        psycopg2.connect(os.environ["DATABASE_URL"]) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute(
            """
            SELECT id FROM bursar.credit_leases
            WHERE tenant_id = %s AND idempotency_key = 'personal:reserve'
            """,
            (os.environ["BURSAR_TENANT_ID"],),
        )
        env["LEASE_ID"] = str(cursor.fetchone()[0])
    for language in ("python", "javascript"):
        call(language, "reserve", True)
    call("javascript", "settle")
    for language in ("python", "go"):
        call(language, "settle", True)
    assert service.get_balance(user).balance == Decimal(8)
    with (
        psycopg2.connect(os.environ["DATABASE_URL"]) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute(
            """
            SELECT idempotency_key, requested, charged, billing_disposition
            FROM bursar.credit_usage_charges
            WHERE tenant_id = %s AND idempotency_key IN
                ('personal:debit', 'personal:record', 'personal:settle')
            ORDER BY idempotency_key
            """,
            (os.environ["BURSAR_TENANT_ID"],),
        )
        rows = cursor.fetchall()
        assert len(rows) == 3, rows
        assert [(row[0], row[1], row[2], row[3]) for row in rows] == [
            ("personal:debit", Decimal(1), Decimal(1), "billable"),
            ("personal:record", Decimal(1), Decimal(0), "record_only"),
            ("personal:settle", Decimal(1), Decimal(1), "billable"),
        ], rows

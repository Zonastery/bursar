"""Exercise one durable receipt across the three installed SDK consumers.

Run after package-smoke has built the consumers and bootstrapped its tenant.
The orchestrator intentionally requires a disposable package-smoke database.
"""

import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import psycopg2
from bursar.credits.postgres.store import PostgresStore

owner = "00000000-0000-4000-8000-000000000291"
member = "00000000-0000-4000-8000-000000000292"
other_member = "00000000-0000-4000-8000-000000000294"
fixture_dir = Path(__file__).resolve().parent
if len(sys.argv) != 3:
    raise SystemExit("usage: team-parity.py <javascript-script> <go-executable>")
with PostgresStore(
    os.environ["DATABASE_URL"],
    tenant_id=os.environ["BURSAR_TENANT_ID"],
    provider_environment="test",
) as store:
    team = store.create_team(
        owner, "Mixed SDK team", Decimal(5), idempotency_key="parity:team"
    )
    store.add_team_member(team.team_id, member)
    store.add_team_member(team.team_id, other_member)
    env = dict(
        os.environ, TEAM_ID=team.team_id, MEMBER_ID=member, OTHER_MEMBER_ID=other_member
    )
    commands = {
        "python": [sys.executable, str(fixture_dir / "python-team-parity.py")],
        "javascript": ["node", str(Path(sys.argv[1]).resolve())],
        "go": [str(Path(sys.argv[2]).resolve())],
    }

    def call(language, phase, replay=False):
        subprocess.run(
            commands[language],
            check=True,
            env=dict(env, PARITY_PHASE=phase, EXPECT_REPLAY="1" if replay else "0"),
        )

    call("python", "free")
    call("javascript", "free", True)
    call("go", "free", True)
    call("javascript", "jsfree")
    call("python", "jsfree", True)
    call("go", "jsfree", True)
    call("go", "paid")
    call("python", "paid", True)
    call("javascript", "paid", True)
    for language in commands:
        call(language, "free", True)
        call(language, "conflict")
        call(language, "conflict_member")
        call(language, "conflict_operation")
    assert store.remove_team_member(team.team_id, member)
    for language in commands:
        call(language, "free", True)
        call(language, "denied")
    assert store.get_team_balance(team.team_id).balance == Decimal(4)
    with (
        psycopg2.connect(os.environ["DATABASE_URL"]) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "SELECT idempotency_key, amount, balance_after, ledger_entry_id, metadata FROM bursar.credit_team_usage_charges WHERE team_id = %s ORDER BY idempotency_key",
            (team.team_id,),
        )
        rows = cursor.fetchall()
        assert len(rows) == 3, rows
        free, jsfree, paid = rows
        assert free[:3] == ("parity:free", Decimal(0), Decimal(5)) and free[3] is None
        assert (
            jsfree[:3] == ("parity:js-free", Decimal(0), Decimal(5))
            and jsfree[3] is None
        )
        assert (
            paid[:3] == ("parity:paid", Decimal(1), Decimal(4)) and paid[3] is not None
        )
        expected = {
            "operation": "completion",
            "measures": {
                "tokens": "0",
                "large": "9007199254740993",
                "fraction": "1.23",
            },
            "dimensions": {"enabled": True},
            "breakdownTotal": "0.000000",
            "idempotency_key": "parity:free",
            "traceId": "0123456789abcdef0123456789abcdef",
            "spanId": "0123456789abcdef",
            "providerRequestId": "request",
            "referenceType": "job",
            "referenceId": "42",
            "nested": {"value": None},
        }
        assert free[4] == expected, free[4]
        cursor.execute(
            "SELECT count(*), COALESCE(sum(amount), 0) FROM bursar.credit_ledger_entries WHERE id = %s",
            (paid[3],),
        )
        assert cursor.fetchone() == (1, Decimal(-1))
        cursor.execute(
            """
            SELECT count(*), COALESCE(sum(entry.amount), 0)
            FROM bursar.credit_ledger_entries AS entry
            JOIN bursar.credit_accounts AS account ON account.id = entry.account_id
            JOIN bursar.credit_teams AS team ON team.subject_id = account.subject_id
            WHERE team.id = %s AND entry.kind = 'usage'
            """,
            (team.team_id,),
        )
        assert cursor.fetchone() == (1, Decimal(-1))

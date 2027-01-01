"""Receipt ownership and admission against cached policy windows."""

from copy import deepcopy
from decimal import Decimal
from uuid import uuid4

import psycopg2
import pytest

from bursar.credits.postgres.store import PostgresStore
from bursar.credits.service import CreditsService
from bursar.credits.store import CreateLeaseOptions, SettleLeaseOptions
from tests.conftest import TEST_TENANT_ID
from tests.test_store_integration import CONFIG

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("action", ["renew", "settle", "sweep", "replay"])
def test_lease_expires_inside_an_open_transaction(pg_store: PostgresStore, action: str) -> None:
    service = CreditsService(store=pg_store)
    service.catalog.publish_and_activate(deepcopy(CONFIG))
    user = str(uuid4())
    service.add_credits(user, Decimal("5"), idempotency_key="initial")
    create = "SELECT lease_id, status FROM bursar.create_lease_for_operation(%s, 'completion', 1, 'hold')"
    with psycopg2.connect(pg_store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute(create, (user,))
        lease_id, status = cursor.fetchone()
        assert status == "active"
        # Place the deadline after transaction start but before the next RPC.
        cursor.execute("UPDATE bursar.credit_leases SET expires_at = clock_timestamp() WHERE id = %s", (lease_id,))
        if action == "renew":
            cursor.execute("SELECT error_code FROM bursar.change_lease(%s, %s, 'renew', '1 hour')", (user, lease_id))
            assert cursor.fetchone() == ("expired_lease",)
        elif action == "settle":
            cursor.execute("SELECT error_code FROM bursar.settle_lease(%s, %s, 1, 'settle')", (user, lease_id))
            assert cursor.fetchone() == (None,)
        elif action == "sweep":
            cursor.execute("SELECT expired FROM bursar.expire_leases()")
            assert cursor.fetchone() == (1,)
        else:
            cursor.execute(create, (user,))
            assert cursor.fetchone() == (lease_id, "active")
        cursor.execute("SELECT status, usage_charge_id FROM bursar.credit_leases WHERE id = %s", (lease_id,))
        row = cursor.fetchone()
        assert row is not None
        status, charge_id = row
        assert status == ("settled" if action == "settle" else "active" if action == "replay" else "expired")
        assert (charge_id is not None) == (action == "settle")


@pytest.mark.parametrize("settle", [False, True], ids=["direct", "settlement"])
def test_charge_reclaims_expired_allowance_and_quota_holds(pg_store: PostgresStore, settle: bool) -> None:
    config = deepcopy(CONFIG)
    window = {"type": "plan_assignment", "interval": {"unit": "month", "count": 1}, "timezone": "UTC"}
    plan = config["plans"]["pro"]
    plan["allowed_operations"] = ["completion"]
    plan["credit_allowance"] = {"amount": "2", "priority": 5, "window": window}
    plan["quotas"] = {
        "tokens": {
            "operation": "completion",
            "measure": "input_tokens",
            "limit": "2",
            "window": window,
            "enforcement": "block",
            "emit_at_percent": [100],
        }
    }
    CreditsService(store=pg_store).catalog.publish_and_activate(config)
    user = str(uuid4())
    pg_store.set_user_plan(user, "pro")

    def reserve(key: str, amount: int) -> str:
        lease = pg_store.create_lease(
            user,
            Decimal(amount),
            "completion",
            CreateLeaseOptions(idempotency_key=key, measures={"input_tokens": amount}),
        )
        assert lease.lease_id is not None
        return lease.lease_id

    expired = reserve("expired", 1 if settle else 2)
    active = reserve("active", 1) if settle else None
    assert pg_store.get_quota_state(user)[0].reserved == 2
    with psycopg2.connect(pg_store.database_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE bursar.credit_leases
            SET created_at = now() - interval '2 minutes', expires_at = now() - interval '1 minute'
            WHERE id = %s
            """,
            (expired,),
        )

    if active is None:
        charge = pg_store.deduct_with_allowance(
            user, Decimal("2"), operation="completion", measures={"input_tokens": 2}, idempotency_key="charge"
        )
    else:
        charge = pg_store.settle_lease(
            user, active, Decimal("2"), SettleLeaseOptions(idempotency_key="charge", measures={"input_tokens": 2})
        )
    assert charge.error is None and charge.allowance_consumed == 2 and charge.amount == 0
    quota = pg_store.get_quota_state(user)[0]
    assert (quota.reserved, quota.consumed) == (0, 2)
    assert [event.event_type for event in pg_store.list_quota_events(user)] == ["threshold"]
    assert pg_store._client.callproc("bursar.expire_leases", [10])[0] == 0


def test_lease_cannot_reference_another_accounts_charge(pg_store: PostgresStore) -> None:
    service = CreditsService(store=pg_store)
    service.catalog.publish_and_activate(deepcopy(CONFIG))
    owner, other = str(uuid4()), str(uuid4())
    service.add_credits(owner, Decimal("5"), idempotency_key="owner")
    service.add_credits(other, Decimal("5"), idempotency_key="other")
    lease = pg_store.create_lease(owner, Decimal("1"), "completion", CreateLeaseOptions(idempotency_key="hold"))
    charge = pg_store.deduct_with_allowance(other, Decimal("1"), operation="completion", idempotency_key="charge")
    assert lease.lease_id is not None and charge.usage_charge_id is not None
    with psycopg2.connect(pg_store.database_url) as connection, connection.cursor() as cursor:
        with pytest.raises(psycopg2.errors.ForeignKeyViolation):
            cursor.execute(
                """
                UPDATE bursar.credit_leases
                SET status = 'settled', usage_charge_id = %s,
                    settlement_request_digest = decode(repeat('00', 32), 'hex')
                WHERE id = %s
                """,
                (charge.usage_charge_id, lease.lease_id),
            )

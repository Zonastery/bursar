"""Lease admissions, late settlement and previews against PostgreSQL."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql

from bursar import IdempotencyConflictError, InsufficientCreditsError, LeaseSettledError
from bursar.credits.service import CreditsService
from bursar.credits.service_types import CanAffordOptions, CanAffordRequest, CreditsServiceOptions, ReserveOptions
from bursar.credits.store import CreateLeaseOptions, SettleLeaseOptions
from bursar.credits.types import CreditMetadata
from bursar.telemetry import NOOP_INSTRUMENTATION
from tests.test_store_integration import CONFIG, _run_with_concurrent_stores

pytestmark = pytest.mark.integration


def _service(
    store, *, allowance=None, credit_line=None, quota=None, quota_unit="month", allowance_priority=5, options=None
):
    config = deepcopy(CONFIG)
    plan = config["plans"]["pro"]
    plan["allowed_operations"] = ["completion", "job"]
    config["pricing"]["operations"]["job"] = {"measures": {}}
    config["pricing"]["rate_cards"]["standard"]["operations"]["job"] = {"charge": {"type": "flat", "amount": "2"}}
    window = {"type": "plan_assignment", "interval": {"unit": "month", "count": 1}, "timezone": "UTC"}
    if allowance is not None:
        plan["credit_allowance"] = {"amount": str(allowance), "priority": allowance_priority, "window": window}
    if credit_line is not None:
        plan["credit_line"] = str(credit_line)
    if quota is not None:
        plan["quotas"] = {
            "tokens": {
                "operation": "completion",
                "measure": "input_tokens",
                "limit": str(quota),
                "window": {"type": "plan_assignment", "interval": {"unit": quota_unit, "count": 1}, "timezone": "UTC"},
                "enforcement": "block",
            }
        }
    service = CreditsService(store, options=options)
    service.catalog.publish_and_activate(config)
    return service


def _reserve(service, user, key, amount=None, **options):
    return service.reserve(user, amount, ReserveOptions(idempotency_key=key, operation_type="completion", **options))


@pytest.mark.parametrize("mode", ["allowance", "credit", "line", "empty"])
def test_unknown_cost_needs_spendable_capacity(pg_store, mode):
    service = _service(
        pg_store, allowance=1 if mode == "allowance" else None, credit_line=1 if mode == "line" else None
    )
    user = str(uuid4())
    service.set_user_plan(user, "pro")
    if mode == "credit":
        service.add_credits(user, 1, idempotency_key="seed")
    if mode == "empty":
        with pytest.raises(InsufficientCreditsError):
            _reserve(service, user, "unknown")
        assert _reserve(service, user, "free", 0).status == "active"
    else:
        lease = _reserve(service, user, "unknown")
        assert lease.amount == 0 and lease.status == "active"
        with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT reserved_amount, reserved_allowance FROM bursar.credit_leases WHERE id = %s", (lease.lease_id,)
            )
            assert cur.fetchone() == (None, Decimal(0))


def test_retry_release_expiry_and_settled_key(pg_store):
    service = _service(pg_store)
    user = str(uuid4())
    service.add_credits(user, 5, idempotency_key="seed")
    lease = _reserve(service, user, "job", 1, ttl=10)
    renewed = _reserve(service, user, "job", 3, ttl=100)
    assert lease.lease_id is not None and lease.expires_at is not None and renewed.expires_at is not None
    assert renewed.lease_id == lease.lease_id and renewed.amount == 1 and renewed.expires_at > lease.expires_at
    service.release(user, lease.lease_id)
    again = _reserve(service, user, "job", 2)
    assert again.lease_id == lease.lease_id and again.amount == 2
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE bursar.credit_leases SET created_at = now() - interval '2 minutes', "
            "expires_at = now() - interval '1 minute' WHERE id = %s",
            (lease.lease_id,),
        )
    assert _reserve(service, user, "job", 3).amount == 3
    service.settle(user, lease.lease_id)
    with pytest.raises(LeaseSettledError):
        _reserve(service, user, "job", 3)
    with pytest.raises(IdempotencyConflictError):
        service.reserve(user, 0, ReserveOptions(idempotency_key="job", operation_type="other"))


def test_expired_settlement_overrun_and_exact_replay(pg_store):
    service = _service(pg_store, allowance=2)
    user = str(uuid4())
    service.set_user_plan(user, "pro")
    lease = _reserve(service, user, "one", 1)
    assert lease.lease_id is not None
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE bursar.credit_leases SET created_at = now() - interval '2 minutes', "
            "expires_at = now() - interval '1 minute' WHERE id = %s",
            (lease.lease_id,),
        )
    settled = service.settle(user, lease.lease_id, 7)
    assert settled.amount == 0 and settled.allowance_consumed == 7
    assert service.settle(user, lease.lease_id, 7).idempotent
    with pytest.raises(IdempotencyConflictError):
        service.settle(user, lease.lease_id, 6)
    allowance = service.check_allowance(user)
    assert allowance is not None and allowance.allowance_remaining == 0


def test_preview_is_rolled_back_and_matches_admission(pg_store):
    service = _service(pg_store, allowance=2, quota=1)
    user = str(uuid4())
    service.set_user_plan(user, "pro")
    results = service.can_afford_many(
        user,
        [
            CanAffordRequest(estimate=None, operation_type="completion"),
            CanAffordRequest(estimate=3, operation_type="completion"),
        ],
    )
    assert [(r.affordable, r.spendable, r.cost, r.reason) for r in results] == [
        (True, 2, None, None),
        (False, 2, 3, "insufficient_credits"),
    ]
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        for table in ("credit_leases", "quota_events", "quota_usage_events"):
            cur.execute(sql.SQL("SELECT count(*) FROM bursar.{}").format(sql.Identifier(table)))
            assert cur.fetchone() == (0,)
        cur.execute("SELECT allowance, reserved, consumed FROM bursar.allowance_windows")
        assert cur.fetchone() == (2, 0, 0)
    assert service.get_balance(user).balance == 0
    quota = service.get_quota_state(user)[0]
    assert quota.consumed == 0 and quota.reserved == 0
    assert _reserve(service, user, "real").status == "active"
    assert service.can_afford(user, 3, CanAffordOptions(operation_type="completion")).reason == "insufficient_credits"


def test_job_lifecycle(pg_store):
    instrumentation = MagicMock(wraps=NOOP_INSTRUMENTATION)
    service = _service(pg_store, options=CreditsServiceOptions(instrumentation=instrumentation))
    user = str(uuid4())
    service.add_credits(user, 10, idempotency_key="seed")
    instrumentation.reset_mock()
    hold = service.hold_job(user, "job", job_key="job")
    assert instrumentation.run.call_count == 1
    assert instrumentation.run.call_args.args[:2] == ("credits.reserve", None)
    assert hold.status == "active"
    instrumentation.reset_mock()
    with pytest.raises(ValueError, match="job_key"):
        service.hold_job(user, "job", job_key=" ")
    assert instrumentation.run.call_count == 1
    assert instrumentation.run.call_args.args[:2] == ("credits.reserve", None)
    assert service.hold_job(user, "job", job_key="job").lease_id == hold.lease_id
    assert service.settle_job(user, "job").amount == 2
    assert service.settle_job(user, "job").idempotent
    instrumentation.reset_mock()
    assert service.hold_job(user, "job", job_key="job").status == "settled"
    assert instrumentation.run.call_count == 1
    assert instrumentation.run.call_args.args[:2] == ("credits.reserve", None)
    assert service.release_job(user, "missing") is None
    second = service.hold_job(user, "job", job_key="other")
    released = service.release_job(user, "other")
    assert released is not None and released.released
    assert service.hold_job(user, "job", job_key="other").lease_id == second.lease_id


def test_simultaneous_last_unit(pg_store, pg_database_url):
    service = _service(pg_store)
    user = str(uuid4())
    service.add_credits(user, 1, idempotency_key="seed")
    results = _run_with_concurrent_stores(
        pg_database_url,
        2,
        lambda store, i: store.create_lease(
            user, Decimal(1), "completion", CreateLeaseOptions(idempotency_key=f"hold-{i}")
        ),
    )
    assert sorted(result.error or "ok" for result in results) == ["insufficient_credits", "ok"]


def test_allowance_is_independent_of_existing_debt(pg_store):
    service = _service(pg_store, allowance=3)
    user = str(uuid4())
    service.add_credits(user, 1, idempotency_key="seed")
    lease = _reserve(service, user, "debt", 1)
    assert lease.lease_id is not None
    assert service.settle(user, lease.lease_id, 5).balance_after == -4
    service.set_user_plan(user, "pro")
    assert _reserve(service, user, "allowed", 2).amount == 2
    assert service.can_afford(user, None, CanAffordOptions(operation_type="completion")).affordable
    direct = pg_store.deduct_with_allowance(user, Decimal(1), operation="completion", idempotency_key="allowance")
    assert direct.error is None and direct.allowance_consumed == 1 and direct.balance_after == -4


def test_unknown_quota_measure_is_allowed_only_below_limit(pg_store):
    service = _service(pg_store, allowance=5, quota=1)
    user = str(uuid4())
    service.set_user_plan(user, "pro")
    unknown = _reserve(service, user, "unknown")
    assert unknown.lease_id is not None
    assert service.get_quota_state(user)[0].reserved == 0
    service.release(user, unknown.lease_id)
    known = pg_store.create_lease(
        user, Decimal(0), "completion", CreateLeaseOptions(idempotency_key="known", measures={"input_tokens": 1})
    )
    assert known.error is None
    assert service.can_afford(user, None, CanAffordOptions(operation_type="completion")).reason == "quota_exceeded"
    assert (
        pg_store.create_lease(user, None, "completion", CreateLeaseOptions(idempotency_key="blocked")).error
        == "quota_exceeded"
    )
    direct = pg_store.deduct_with_allowance(user, Decimal(0), operation="completion", idempotency_key="direct")
    assert direct.error == "missing_quota_measure"
    service.release(user, known.lease_id)
    retried = pg_store.create_lease(
        user, Decimal(0), "completion", CreateLeaseOptions(idempotency_key="known", measures={"input_tokens": 1})
    )
    assert retried.lease_id == known.lease_id and retried.error is None
    assert service.get_quota_state(user)[0].reserved == 1


def test_preview_does_not_create_subject_or_account(pg_store):
    service = _service(pg_store)
    user = str(uuid4())
    preview = service.can_afford(user, 0, CanAffordOptions(operation_type="completion"))
    assert preview.affordable and preview.spendable == 0
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM bursar.subjects WHERE id = %s", (user,))
        assert cur.fetchone() == (0,)
        cur.execute("SELECT count(*) FROM bursar.credit_accounts WHERE subject_id = %s", (user,))
        assert cur.fetchone() == (0,)


def test_preview_request_count_boundaries(pg_store):
    service = _service(pg_store)
    user = str(uuid4())
    request = CanAffordRequest(estimate=0, operation_type="completion")
    assert len(service.can_afford_many(user, [request] * 100)) == 100
    for requests in ([], [request] * 101):
        with pytest.raises(ValueError, match="between 1 and 100"):
            service.can_afford_many(user, requests)


@pytest.mark.parametrize("plan", ["allowance", "line", "prepaid", "none"])
def test_late_settlement_across_plan_types(pg_store, plan):
    service = _service(
        pg_store, allowance=3 if plan == "allowance" else None, credit_line=3 if plan == "line" else None
    )
    user = str(uuid4())
    if plan != "none":
        service.set_user_plan(user, "pro")
    if plan in ("prepaid", "none"):
        service.add_credits(user, 1, idempotency_key="seed")
    lease = _reserve(service, user, "lease", 1)
    assert lease.lease_id is not None
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE bursar.credit_leases SET created_at = now() - interval '2 minutes', "
            "expires_at = now() - interval '1 minute' WHERE id = %s",
            (lease.lease_id,),
        )
    assert pg_store._client.callproc("bursar.expire_leases", [100])[0] == 1
    result = service.settle(user, lease.lease_id, 5)
    assert result.amount + result.allowance_consumed == 5
    assert result.allowance_consumed == (5 if plan == "allowance" else 0)


def test_settlement_preserves_other_allowance_holds(pg_store):
    service = _service(pg_store, allowance=5)
    user = str(uuid4())
    service.set_user_plan(user, "pro")
    first = _reserve(service, user, "first", 2)
    second = _reserve(service, user, "second", 2)
    assert first.lease_id is not None and second.lease_id is not None
    assert service.settle(user, first.lease_id, 6).allowance_consumed == 6
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT status, reserved_allowance FROM bursar.credit_leases WHERE id = %s", (second.lease_id,))
        assert cur.fetchone() == ("active", Decimal(2))
        cur.execute("SELECT reserved, consumed FROM bursar.allowance_windows")
        assert cur.fetchone() == (Decimal(2), Decimal(6))
    assert service.settle(user, second.lease_id).allowance_consumed == 2


@pytest.mark.parametrize(
    ("priority", "credit_line", "cost", "covered", "balance"),
    [
        (5, 0, 1, 1, 2),
        (5, 0, 4, 3, 1),
        (5, 0, 7, 5, 0),
        (25, 0, 1, 0, 1),
        (25, 0, 4, 2, 0),
        (25, 0, 7, 5, 0),
        (25, 2, 7, 3, -2),
    ],
)
def test_settlement_splits_allowance_credits_and_overrun(pg_store, priority, credit_line, cost, covered, balance):
    service = _service(pg_store, allowance=3, credit_line=credit_line or None, allowance_priority=priority)
    user = str(uuid4())
    service.set_user_plan(user, "pro")
    service.add_credits(user, 2, idempotency_key="seed")
    lease = _reserve(service, user, "hold", 0)
    assert lease.lease_id is not None
    result = service.settle(user, lease.lease_id, cost)
    assert result.allowance_consumed == covered
    assert result.amount == cost - covered and result.balance_after == balance


@pytest.mark.parametrize("terminal", ["released", "expired"])
def test_readmission_rechecks_current_policy_after_compaction(pg_store, terminal):
    service = _service(pg_store, allowance=3)
    user = str(uuid4())
    service.set_user_plan(user, "pro")
    lease = _reserve(service, user, "job", 2, metadata=CreditMetadata.model_validate({"note": "old payload"}))
    assert lease.lease_id is not None
    if terminal == "released":
        service.release(user, lease.lease_id)
    else:
        with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE bursar.credit_leases SET created_at = now() - interval '2 minutes', "
                "expires_at = now() - interval '1 minute' WHERE id = %s",
                (lease.lease_id,),
            )
        assert pg_store._client.callproc("bursar.expire_leases", [100])[0] == 1
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL session_replication_role = replica")
        cur.execute(
            "UPDATE bursar.credit_leases SET updated_at = now() - interval '400 days' WHERE id = %s",
            (lease.lease_id,),
        )
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL ROLE bursar_operator")
        cur.execute("SELECT bursar.run_storage_maintenance(now())")
        result = cur.fetchone()
        assert result is not None and result[0]["terminal_leases_compacted"] == 1
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT metadata, dimensions FROM bursar.credit_leases WHERE id = %s", (lease.lease_id,))
        assert cur.fetchone() == ({}, {})
    service.unset_user_plan(user)
    with pytest.raises(InsufficientCreditsError):
        _reserve(service, user, "job", 2)
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM bursar.credit_leases WHERE id = %s", (lease.lease_id,))
        assert cur.fetchone() == (terminal,)
    service.set_user_plan(user, "pro")
    assert _reserve(service, user, "job", 2).lease_id == lease.lease_id


def test_settlement_retains_plan_and_quota_anchor_after_plan_ends(pg_store):
    service = _service(pg_store, allowance=3, quota=2, quota_unit="day")
    user = str(uuid4())
    service.set_user_plan(user, "pro", plan_assigned_at=datetime.now(UTC) - timedelta(days=2))
    lease = pg_store.create_lease(
        user, Decimal(1), "completion", CreateLeaseOptions(idempotency_key="lease", measures={"input_tokens": 1})
    )
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE bursar.credit_leases SET created_at = now() - interval '1 day', "
            "expires_at = now() - interval '1 minute' WHERE id = %s",
            (lease.lease_id,),
        )
    service.unset_user_plan(user)
    result = service.settle(user, lease.lease_id, 2)
    assert result.allowance_consumed == 2
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT event_at < now() - interval '23 hours', amount FROM bursar.quota_usage_events")
        assert cur.fetchone() == (True, Decimal(1))
        cur.execute(
            "SELECT w.window_start <= l.created_at AND l.created_at < w.window_end, w.window_end < now() "
            "FROM bursar.quota_usage_events e JOIN bursar.quota_windows w ON w.id = e.quota_window_id "
            "JOIN bursar.credit_leases l ON l.usage_charge_id = e.usage_charge_id"
        )
        assert cur.fetchone() == (True, True)


def test_simultaneous_settlement_replays_once(pg_store, pg_database_url):
    service = _service(pg_store)
    user = str(uuid4())
    service.add_credits(user, 3, idempotency_key="seed")
    lease = _reserve(service, user, "hold", 2)
    assert lease.lease_id is not None
    lease_id = lease.lease_id
    results = _run_with_concurrent_stores(
        pg_database_url,
        2,
        lambda store, _: store.settle_lease(user, lease_id, Decimal(2), SettleLeaseOptions(idempotency_key="settle")),
    )
    assert sorted(result.idempotent for result in results) == [False, True]
    assert results[0].usage_charge_id == results[1].usage_charge_id
    assert pg_store.get_balance(user).balance == 1


def test_measure_bounds_are_checked_before_admission(pg_store):
    service = _service(pg_store, quota=1)
    user = str(uuid4())
    service.set_user_plan(user, "pro")
    result = pg_store.create_lease(
        user,
        Decimal(0),
        "completion",
        CreateLeaseOptions(
            idempotency_key="overflow", measures={"input_tokens": "999999999999999999999999999999999999999999999"}
        ),
    )
    assert result.error == "invalid_request"


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "insufficient_credits",
        "feature_not_entitled",
        "operation_not_allowed",
        "quota_exceeded",
        "concurrency_limit",
        "invalid_request",
    ],
)
def test_preview_matches_real_admission_codes(pg_store, case):
    config = deepcopy(CONFIG)
    plan = config["plans"]["pro"]
    plan["allowed_operations"] = ["completion"]
    window = {"type": "plan_assignment", "interval": {"unit": "month", "count": 1}, "timezone": "UTC"}
    if case == "quota_exceeded":
        plan["quotas"] = {
            "tokens": {
                "operation": "completion",
                "measure": "input_tokens",
                "limit": "1",
                "window": window,
                "enforcement": "block",
            }
        }
    if case == "concurrency_limit":
        plan["concurrency"] = {"max_in_flight": 1}
    service = CreditsService(pg_store)
    service.catalog.publish_and_activate(config)
    user = str(uuid4())
    service.set_user_plan(user, "pro")
    if case == "quota_exceeded":
        assert (
            pg_store.create_lease(
                user,
                Decimal(0),
                "completion",
                CreateLeaseOptions(idempotency_key="occupy", measures={"input_tokens": 1}),
            ).error
            is None
        )
    elif case == "concurrency_limit":
        assert _reserve(service, user, "occupy", 0).status == "active"
    operation = "other" if case == "operation_not_allowed" else "completion"
    estimate = Decimal(1) if case == "insufficient_credits" else Decimal(0)
    feature = "missing" if case == "feature_not_entitled" else None
    measures = {"input_tokens": "99999999999999999999999999999999999"} if case == "invalid_request" else {}
    request = {"operation": operation, "estimate": estimate, "feature": feature, "measures": measures}
    preview = pg_store.preview_operations(user, [request], None, None)[0]
    actual = pg_store.create_lease(
        user, estimate, operation, CreateLeaseOptions(idempotency_key="real", feature=feature, measures=measures)
    )
    assert preview["error_code"] == actual.error == (None if case == "ok" else case)


def test_job_settles_after_expiry(pg_store):
    service = _service(pg_store)
    user = str(uuid4())
    service.add_credits(user, 3, idempotency_key="seed")
    lease = service.hold_job(user, "job", job_key="slow")
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE bursar.credit_leases SET created_at = now() - interval '2 minutes', "
            "expires_at = now() - interval '1 minute' WHERE id = %s",
            (lease.lease_id,),
        )
    assert pg_store._client.callproc("bursar.expire_leases", [100])[0] == 1
    assert service.settle_job(user, "slow").amount == 2


def test_next_period_has_full_allowance_after_overrun(pg_store):
    service = _service(pg_store, allowance=3)
    user = str(uuid4())
    service.set_user_plan(user, "pro")
    lease = _reserve(service, user, "previous-period", 1)
    assert lease.lease_id is not None
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE bursar.credit_leases SET created_at = created_at - interval '1 month' WHERE id = %s",
            (lease.lease_id,),
        )
        cur.execute(
            "UPDATE bursar.allowance_windows SET window_start = window_start - interval '1 month', "
            "window_end = window_end - interval '1 month'"
        )
    assert service.settle(user, lease.lease_id, 7).allowance_consumed == 7
    allowance = service.check_allowance(user)
    assert allowance is not None and allowance.allowance_remaining == 3


def test_preview_retries_a_stale_quote(pg_store, monkeypatch):
    from bursar.errors import StoreError

    service = _service(pg_store)
    original = pg_store.preview_operations
    calls = []

    def stale_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise StoreError("stale", details={"sql_state": "PZ003"})
        return original(*args)

    monkeypatch.setattr(pg_store, "preview_operations", stale_once)
    result = service.can_afford(str(uuid4()), 0, CanAffordOptions(operation_type="completion"))
    assert result.affordable and len(calls) == 2


def test_null_actual_is_distinct_from_explicit_held_amount(pg_store):
    service = _service(pg_store)
    user = str(uuid4())
    service.add_credits(user, 3, idempotency_key="seed")
    lease = _reserve(service, user, "hold", 1)
    assert lease.lease_id is not None
    assert service.settle(user, lease.lease_id).amount == 1
    assert service.settle(user, lease.lease_id).idempotent
    with pytest.raises(IdempotencyConflictError):
        service.settle(user, lease.lease_id, 1)
    unknown = _reserve(service, user, "unknown")
    assert unknown.lease_id is not None
    with pytest.raises(ValueError, match="Invalid amount"):
        service.settle(user, unknown.lease_id)


@pytest.mark.parametrize("expired", [False, True])
def test_failed_settlement_restores_original_status(pg_store, expired):
    service = _service(pg_store)
    user = str(uuid4())
    service.add_credits(user, 3, idempotency_key="seed")
    lease = _reserve(service, user, "hold", 1)
    assert lease.lease_id is not None
    if expired:
        with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE bursar.credit_leases SET created_at = now() - interval '2 minutes', "
                "expires_at = now() - interval '1 minute' WHERE id = %s",
                (lease.lease_id,),
            )
        assert pg_store._client.callproc("bursar.expire_leases", [100])[0] == 1
    assert (
        pg_store.deduct_with_allowance(user, Decimal(0), operation="completion", idempotency_key="collision").error
        is None
    )
    result = pg_store.settle_lease(user, lease.lease_id, Decimal(1), SettleLeaseOptions(idempotency_key="collision"))
    assert result.error == "idempotency_conflict"
    with psycopg2.connect(pg_store.database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM bursar.credit_leases WHERE id = %s", (lease.lease_id,))
        assert cur.fetchone() == ("expired" if expired else "active",)
    assert service.settle(user, lease.lease_id).amount == 1

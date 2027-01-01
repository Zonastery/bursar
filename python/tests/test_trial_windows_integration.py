"""Provider-mapped trial transitions against the real subscription RPCs."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import psycopg2
import pytest

from bursar.billing.billing_service import BillingService
from bursar.billing.contracts import CheckoutIntentCreate, CheckoutIntentUpdate
from bursar.billing.postgres.store import PostgresBillingStore
from bursar.billing.types import BillingEventResult, BillingSubscriptionStatus
from bursar.credits.service import CreditsService
from bursar.providers.dodo.event_mapper import handle_dodo_billing_event
from bursar.providers.paddle.event_mapper import handle_paddle_billing_event
from bursar.providers.stripe.event_mapper import handle_stripe_billing_event
from tests.conftest import TEST_TENANT_ID
from tests.test_assignment_windows_integration import _catalog

pytestmark = pytest.mark.integration


def _dodo_sender(billing, subject, start, subscription_id, product_id="prod_dodo_monthly"):
    async def send(kind, key, at, next_billing, *, previous=None, days=14, status="active"):
        data: dict[str, Any] = {
            "subscription_id": subscription_id,
            "status": status,
            "product_id": product_id,
            "created_at": start.isoformat(),
            "trial_period_days": days,
            "previous_billing_date": (previous or start).isoformat(),
            "next_billing_date": next_billing.isoformat(),
        }
        if kind == "payment.succeeded":
            data.update(payment_id=f"pay-{key}", total_amount=5000, tax=0, currency="USD", charge_type="renewal")
        capture = MagicMock()
        capture.ingest_billing_event.return_value = BillingEventResult(handled=True)
        await handle_dodo_billing_event(
            event_id=key,
            event_type=kind,
            event_timestamp=at.isoformat(),
            account_id=subject,
            metadata={},
            data=data,
            sink=capture,
        )
        event = capture.ingest_billing_event.call_args.args[0]
        result = billing.ingest_billing_event(event)
        assert result.handled, result.error
        return event

    return send


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "scenario"),
    [(provider, scenario) for provider in ("stripe", "paddle", "dodo") for scenario in ("ordinary", "upgrade", "lapse")]
    + [("dodo", "upgrade-unused")],
)
async def test_trial_conversion_and_later_renewal(pg_database_url, pg_store, provider, scenario):
    config = _catalog()
    config["commerce"]["providers"]["paddle"] = {"type": "paddle"}
    offers = config["commerce"]["offers"]
    offers["pro_monthly"]["providers"]["paddle"] = {"price_id": "pri_trial_pro"}
    offers["enterprise_yearly"]["providers"]["paddle"] = {"price_id": "pri_trial_enterprise"}
    offers["enterprise_yearly"]["providers"]["dodo"] = {"product_id": "prod_trial_enterprise"}
    credits = CreditsService(store=pg_store)
    credits.catalog.publish_and_activate(config)
    subject = str(uuid4())
    start = (datetime.now(UTC) - timedelta(days=15, hours=3)).replace(microsecond=0)
    trial_end = start + timedelta(days=14)

    with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as billing_store:
        billing = BillingService(billing_store, provisioning=credits)
        intent = None
        if provider == "paddle":
            intent = billing.create_or_get_checkout_intent(
                CheckoutIntentCreate(
                    subject_id=subject,
                    account_id=subject,
                    provider="paddle",
                    operation_key="trial-checkout",
                    checkout_kind="subscription",
                    product_key="pro_monthly",
                    request_digest="34" * 32,
                    expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
                )
            )
            billing_store.update_checkout_intent(intent.id, CheckoutIntentUpdate(provider_session_id="txn-trial"))

        async def send(phase, occurred_at, enterprise=False):
            capture = MagicMock()
            capture.ingest_billing_event.return_value = BillingEventResult(handled=True)
            is_trial = phase in ("trial", "upgrade", "trial-pause", "trial-resume", "trial-renewal") and not (
                provider == "dodo" and phase == "upgrade"
            )
            status = "paused" if phase in ("lapse", "trial-pause") else "trialing" if is_trial else "active"
            paid_anchor = start + timedelta(days=7) if provider == "dodo" and enterprise else trial_end
            period_start = (
                start if is_trial or phase == "lapse" else paid_anchor + timedelta(days=30 if phase == "renewal" else 0)
            )
            period_end = trial_end if is_trial or phase == "lapse" else period_start + timedelta(days=30)
            event_id = f"evt-{provider}-{phase}"
            if provider == "stripe":
                names = {
                    "trial": "customer.subscription.created",
                    "upgrade": "customer.subscription.updated",
                    "trial-pause": "customer.subscription.paused",
                    "trial-resume": "customer.subscription.resumed",
                    "lapse": "customer.subscription.paused",
                    "conversion": "customer.subscription.updated",
                    "renewal": "customer.subscription.updated",
                }
                data = {
                    "id": "sub-trial",
                    "status": status,
                    "trial_end": int(trial_end.timestamp()),
                    "items": {
                        "data": [
                            {
                                "current_period_start": int(period_start.timestamp()),
                                "current_period_end": int(period_end.timestamp()),
                                "price": {"id": "price_yearly_10000" if enterprise else "price_monthly_1000"},
                            }
                        ]
                    },
                }
                await handle_stripe_billing_event(
                    names[phase],
                    event_id,
                    data,
                    subject,
                    {},
                    capture,
                    MagicMock(),
                    event_created=occurred_at.timestamp(),
                )
            elif provider == "paddle":
                names = {
                    "trial": "subscription.created",
                    "upgrade": "subscription.updated",
                    "trial-pause": "subscription.paused",
                    "trial-resume": "subscription.resumed",
                    "lapse": "subscription.paused",
                    "conversion": "subscription.updated",
                    "renewal": "subscription.updated",
                }
                data = {
                    "id": "sub-trial",
                    "status": status,
                    "items": [{"price": {"id": "pri_trial_enterprise" if enterprise else "pri_trial_pro"}}],
                    "billing_cycle": {"interval": "year" if enterprise else "month", "frequency": 1},
                    "current_billing_period": {
                        "starts_at": period_start.isoformat(),
                        "ends_at": period_end.isoformat(),
                    },
                }
                if phase == "trial":
                    assert intent is not None
                    data["transaction_id"] = "txn-trial"
                    data["custom_data"] = {"bursar_account_id": subject, "checkout_intent_id": intent.id}
                await handle_paddle_billing_event(
                    event_type=names[phase],
                    event_id=event_id,
                    occurred_at=occurred_at.isoformat(),
                    data=data,
                    sink=capture,
                )
            else:
                names = {
                    "trial": "subscription.active",
                    "upgrade": "subscription.plan_changed",
                    "trial-pause": "subscription.paused",
                    "trial-resume": "subscription.unpaused",
                    "trial-renewal": "subscription.renewed",
                    "lapse": "subscription.paused",
                    "conversion": "subscription.renewed",
                    "renewal": "subscription.renewed",
                }
                data = {
                    "subscription_id": "sub-trial",
                    "status": "paused" if phase in ("lapse", "trial-pause") else "active",
                    "product_id": "prod_trial_enterprise" if enterprise else "prod_dodo_monthly",
                    "created_at": start.isoformat(),
                    "trial_period_days": 0 if phase == "upgrade" else 14,
                    "previous_billing_date": period_start.isoformat(),
                    "next_billing_date": period_end.isoformat(),
                }
                await handle_dodo_billing_event(
                    event_id=event_id,
                    event_type=names[phase],
                    data=data,
                    event_timestamp=occurred_at.isoformat(),
                    account_id=subject,
                    metadata={},
                    sink=capture,
                )
            event = capture.ingest_billing_event.call_args.args[0]
            event.account_id = subject
            result = billing.ingest_billing_event(event)
            assert result.handled, result.error
            return event

        trial = await send("trial", start + timedelta(seconds=1))
        assert trial.subscription.status == BillingSubscriptionStatus.trialing
        initial = credits.check_allowance(subject)
        assert initial is not None and (initial.allowance_total, initial.allowance_remaining) == (100, 100)

        if scenario == "ordinary":
            await send("trial-pause", start + timedelta(days=1))
            resumed = await send("trial-resume", start + timedelta(days=2))
            assert resumed.subscription.status == BillingSubscriptionStatus.trialing
            if provider == "dodo":
                renewed = await send("trial-renewal", start + timedelta(days=3))
                assert renewed.subscription.status == BillingSubscriptionStatus.trialing
            current = billing_store.get_billing_subscription(provider, "sub-trial")
            assert current is not None and current.status == BillingSubscriptionStatus.trialing
            allowance = credits.check_allowance(subject)
            assert allowance is not None and datetime.fromisoformat(allowance.period_start) == start

        enterprise = scenario in ("upgrade", "upgrade-unused")
        if enterprise:
            if provider == "dodo" and scenario == "upgrade":
                spent = pg_store.deduct_with_allowance(
                    subject,
                    Decimal("100"),
                    operation="inference",
                    measures={"tokens": 1},
                    idempotency_key="spend-trial-before-upgrade",
                )
                assert spent.error is None and spent.allowance_consumed == 100
            changed = await send("upgrade", start + timedelta(days=7), enterprise=True)
            if provider == "dodo":
                assert changed.subscription.status == BillingSubscriptionStatus.active
                assert changed.subscription.trial_end is None
                paid = credits.check_allowance(subject)
                assert paid is not None and (paid.allowance_total, paid.allowance_remaining) == (200, 200)
                assert datetime.fromisoformat(paid.period_start) == start + timedelta(days=7)
                stored = billing_store.get_billing_subscription(provider, "sub-trial")
                assert stored is not None and stored.trial_end is not None
                assert datetime.fromisoformat(stored.trial_end) == start + timedelta(days=7)
                paid_usage = pg_store.deduct_with_allowance(
                    subject, Decimal("10"), operation="inference", measures={"tokens": 1}, idempotency_key="paid"
                )
                assert paid_usage.error is None and paid_usage.allowance_consumed == 10
                await send("renewal", start + timedelta(days=37, hours=2), enterprise=True)
                after = credits.check_allowance(subject)
                assert after is not None and (after.allowance_total, after.allowance_remaining) == (200, 190)
                assert datetime.fromisoformat(after.period_start) == start + timedelta(days=7)
                return
            assert changed.subscription.status == BillingSubscriptionStatus.trialing
        trial_allowance = credits.check_allowance(subject)
        assert trial_allowance is not None
        expected = Decimal("150") if enterprise else Decimal("100")
        assert trial_allowance.allowance_total == expected
        spent = pg_store.deduct_with_allowance(
            subject, expected, operation="inference", measures={"tokens": 1}, idempotency_key="spend-trial"
        )
        assert spent.error is None and spent.allowance_consumed == expected
        exhausted = credits.check_allowance(subject)
        assert exhausted is not None and exhausted.allowance_remaining == 0

        if scenario == "lapse":
            await send("lapse", trial_end + timedelta(seconds=1))
            assert credits.get_user_plan(subject).plan_key == "free"
            lapsed = credits.check_allowance(subject)
            assert lapsed is not None and (lapsed.allowance_total, lapsed.allowance_remaining) == (0, 0)
        await send("conversion", trial_end + timedelta(hours=1), enterprise=enterprise)
        paid = credits.check_allowance(subject)
        paid_total = Decimal("200") if enterprise else Decimal("100")
        assert paid is not None and (paid.allowance_total, paid.allowance_remaining) == (paid_total, paid_total)
        assert datetime.fromisoformat(paid.period_start) == trial_end
        subscription = billing_store.get_billing_subscription(provider, "sub-trial")
        assert subscription is not None and subscription.trial_end is not None
        assert datetime.fromisoformat(subscription.trial_end) == trial_end
        paid_usage = pg_store.deduct_with_allowance(
            subject, Decimal("10"), operation="inference", measures={"tokens": 1}, idempotency_key="spend-paid"
        )
        assert paid_usage.error is None and paid_usage.allowance_consumed == 10
        await send("renewal", trial_end + timedelta(days=30, hours=2), enterprise=enterprise)
        after = credits.check_allowance(subject)
        assert after is not None and (after.allowance_total, after.allowance_remaining) == (paid_total, paid_total - 10)
        assert datetime.fromisoformat(after.period_start) == trial_end


@pytest.mark.asyncio
async def test_dodo_extended_trial_uses_next_billing_date(pg_database_url, pg_store):
    credits = CreditsService(store=pg_store)
    credits.catalog.publish_and_activate(_catalog())
    subject = str(uuid4())
    start = (datetime.now(UTC) - timedelta(days=31, hours=3)).replace(microsecond=0)
    nominal_end = start + timedelta(days=14)
    extended_end = start + timedelta(days=30)
    with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as store:
        billing = BillingService(store, provisioning=credits)
        send = _dodo_sender(billing, subject, start, "sub-extended")

        await send("subscription.active", "trial-start", start + timedelta(seconds=1), nominal_end)
        await send("subscription.updated", "trial-extension", start + timedelta(days=10), extended_end)
        await send("subscription.updated", "after-nominal-end", start + timedelta(days=20), extended_end)
        subscription = store.get_billing_subscription("dodo", "sub-extended")
        assert subscription is not None and subscription.status == BillingSubscriptionStatus.trialing
        assert subscription.trial_end is not None and datetime.fromisoformat(subscription.trial_end) == extended_end
        assert credits.get_user_plan(subject).plan_assigned_at == start

        await send(
            "subscription.renewed",
            "trial-conversion",
            extended_end,
            extended_end + timedelta(days=30),
            previous=extended_end,
        )
        subscription = store.get_billing_subscription("dodo", "sub-extended")
        assert subscription is not None and subscription.status == BillingSubscriptionStatus.active
        assert subscription.trial_end is not None and datetime.fromisoformat(subscription.trial_end) == extended_end
        assert credits.get_user_plan(subject).plan_assigned_at == extended_end
        allowance = credits.check_allowance(subject)
        assert allowance is not None and (allowance.allowance_total, allowance.allowance_remaining) == (100, 100)
        assert datetime.fromisoformat(allowance.period_start) == extended_end
        await send(
            "subscription.renewed",
            "later-renewal",
            extended_end + timedelta(days=30),
            extended_end + timedelta(days=60),
            previous=extended_end + timedelta(days=30),
        )
        assert credits.get_user_plan(subject).plan_assigned_at == extended_end


@pytest.mark.asyncio
async def test_dodo_trial_extended_again_and_resumed_after_nominal_end(pg_database_url, pg_store):
    credits = CreditsService(store=pg_store)
    credits.catalog.publish_and_activate(_catalog())
    subject = str(uuid4())
    start = (datetime.now(UTC) - timedelta(days=22)).replace(microsecond=0)
    end = start + timedelta(days=14)
    with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as store:
        billing = BillingService(store, provisioning=credits)
        send = _dodo_sender(billing, subject, start, "sub-extended-twice")

        await send("subscription.active", "start", start + timedelta(seconds=1), end)
        stored = store.get_billing_subscription("dodo", "sub-extended-twice")
        assert (
            stored is not None and stored.status == BillingSubscriptionStatus.trialing and stored.trial_end is not None
        )
        assert datetime.fromisoformat(stored.trial_end) == end
        await send("subscription.updated", "extend-30", start + timedelta(days=10), start + timedelta(days=30))
        mapped = await send("subscription.updated", "extend-40", start + timedelta(days=20), start + timedelta(days=40))
        assert mapped.subscription.status == BillingSubscriptionStatus.active
        stored = store.get_billing_subscription("dodo", "sub-extended-twice")
        assert (
            stored is not None and stored.status == BillingSubscriptionStatus.trialing and stored.trial_end is not None
        )
        assert datetime.fromisoformat(stored.trial_end) == start + timedelta(days=40)
        await send("subscription.paused", "pause", start + timedelta(days=20, hours=1), start + timedelta(days=40))
        await send("subscription.unpaused", "resume", start + timedelta(days=20, hours=2), start + timedelta(days=40))
        stored = store.get_billing_subscription("dodo", "sub-extended-twice")
        assert (
            stored is not None and stored.status == BillingSubscriptionStatus.trialing and stored.trial_end is not None
        )
        assert datetime.fromisoformat(stored.trial_end) == start + timedelta(days=40)


@pytest.mark.asyncio
async def test_dodo_shortened_trial_conversion_and_paid_cycle(pg_database_url, pg_store):
    config = _catalog()
    config["commerce"]["offers"]["cycle_grant_monthly"]["providers"]["dodo"] = {"product_id": "prod_cycle"}
    credits = CreditsService(store=pg_store)
    credits.catalog.publish_and_activate(config)
    subject = str(uuid4())
    start = (datetime.now(UTC) - timedelta(days=2)).replace(microsecond=0)
    shortened = start + timedelta(days=1, minutes=5)
    with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as store:
        billing = BillingService(store, provisioning=credits)
        send = _dodo_sender(billing, subject, start, "sub-short", "prod_cycle")

        nominal = start + timedelta(days=14)
        await send("subscription.active", "short-start", start + timedelta(seconds=1), nominal)
        await send("subscription.renewed", "usage-only", start + timedelta(hours=12), nominal)
        await send("payment.succeeded", "usage-payment", start + timedelta(hours=12, minutes=1), nominal)
        stored = store.get_billing_subscription("dodo", "sub-short")
        assert stored is not None and stored.status == BillingSubscriptionStatus.trialing
        assert credits.get_balance(subject).balance == 0
        await send("subscription.updated", "shorten", start + timedelta(days=1), shortened)
        mapped = await send(
            "subscription.renewed",
            "short-renew",
            shortened + timedelta(minutes=1),
            shortened + timedelta(days=30),
            previous=shortened,
        )
        assert mapped.subscription.status == BillingSubscriptionStatus.trialing
        stored = store.get_billing_subscription("dodo", "sub-short")
        assert stored is not None and stored.status == BillingSubscriptionStatus.active and stored.trial_end is not None
        assert datetime.fromisoformat(stored.trial_end) == shortened
        await send(
            "payment.succeeded",
            "short-payment",
            shortened + timedelta(minutes=2),
            shortened + timedelta(days=30),
            previous=shortened,
        )
        await send(
            "payment.succeeded",
            "short-payment",
            shortened + timedelta(minutes=2),
            shortened + timedelta(days=30),
            previous=shortened,
        )
        assert credits.get_balance(subject).balance == 5000
        before = credits.check_allowance(subject)
        await send(
            "subscription.updated",
            "short-after",
            shortened + timedelta(minutes=3),
            shortened + timedelta(days=30),
            previous=shortened,
        )
        stored = store.get_billing_subscription("dodo", "sub-short")
        assert stored is not None and stored.status == BillingSubscriptionStatus.active and stored.trial_end is not None
        assert datetime.fromisoformat(stored.trial_end) == shortened
        after = credits.check_allowance(subject)
        assert before is not None and after is not None
        assert (after.period_start, after.allowance_remaining) == (before.period_start, before.allowance_remaining)
        await send(
            "subscription.paused",
            "paid-pause",
            shortened + timedelta(minutes=4),
            shortened + timedelta(days=30),
            previous=shortened,
        )
        await send(
            "subscription.unpaused",
            "paid-resume",
            shortened + timedelta(minutes=5),
            shortened + timedelta(days=30),
            previous=shortened,
        )
        stored = store.get_billing_subscription("dodo", "sub-short")
        assert stored is not None and stored.status == BillingSubscriptionStatus.active
        assert stored.trial_end is not None and datetime.fromisoformat(stored.trial_end) == shortened
        with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
            cur.execute("SELECT count(*) FROM bursar.billing_credit_grants WHERE subject_id = %s", (subject,))
            assert cur.fetchone() == (1,)


@pytest.mark.asyncio
async def test_dodo_first_event_paused_preserves_trial_for_resume(pg_database_url, pg_store):
    credits = CreditsService(store=pg_store)
    credits.catalog.publish_and_activate(_catalog())
    subject = str(uuid4())
    start = (datetime.now(UTC) - timedelta(days=2)).replace(microsecond=0)
    trial_end = start + timedelta(days=14)
    with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as store:
        send = _dodo_sender(BillingService(store, provisioning=credits), subject, start, "sub-first-paused")
        await send("subscription.paused", "first-pause", start + timedelta(seconds=1), trial_end, status="paused")
        stored = store.get_billing_subscription("dodo", "sub-first-paused")
        assert stored is not None and stored.status == BillingSubscriptionStatus.paused
        assert stored.trial_end is not None and datetime.fromisoformat(stored.trial_end) == trial_end
        await send("subscription.unpaused", "first-resume", start + timedelta(days=1), trial_end)
        stored = store.get_billing_subscription("dodo", "sub-first-paused")
        assert stored is not None and stored.status == BillingSubscriptionStatus.trialing
        assert stored.trial_end is not None and datetime.fromisoformat(stored.trial_end) == trial_end


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_dodo_incomplete_subscription_can_begin_trial(pg_database_url, pg_store, expired):
    credits = CreditsService(store=pg_store)
    credits.catalog.publish_and_activate(_catalog())
    subject = str(uuid4())
    start = (datetime.now(UTC) - timedelta(days=2)).replace(microsecond=0)
    with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as store:
        billing = BillingService(store, provisioning=credits)
        send = _dodo_sender(billing, subject, start, "sub-incomplete")

        await send("subscription.updated", "pending", start, start + timedelta(days=3), status="pending")
        if expired:
            await send(
                "subscription.failed", "failed", start + timedelta(hours=1), start + timedelta(days=3), status="failed"
            )
        new_end = start + timedelta(days=14)
        await send("subscription.active", "activated", start + timedelta(days=1), new_end)
        stored = store.get_billing_subscription("dodo", "sub-incomplete")
        assert stored is not None and stored.status == BillingSubscriptionStatus.trialing
        assert stored.trial_end is not None and datetime.fromisoformat(stored.trial_end) == new_end


@pytest.mark.asyncio
@pytest.mark.parametrize("first_is_renewal", [True, False])
async def test_dodo_existing_paid_or_first_late_event_never_starts_trial(pg_database_url, pg_store, first_is_renewal):
    credits = CreditsService(store=pg_store)
    credits.catalog.publish_and_activate(_catalog())
    subject = str(uuid4())
    start = (datetime.now(UTC) - timedelta(days=150 if first_is_renewal else 4)).replace(microsecond=0)
    with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as store:
        billing = BillingService(store, provisioning=credits)
        send = _dodo_sender(billing, subject, start, "sub-paid")

        if first_is_renewal:
            await send("subscription.renewed", "late-first", start + timedelta(days=149), start + timedelta(days=179))
        else:
            await send(
                "subscription.active",
                "paid-start",
                start + timedelta(seconds=1),
                start + timedelta(days=30, seconds=1),
                days=0,
            )
            mapped = await send(
                "subscription.plan_changed", "paid-change", start + timedelta(days=3), start + timedelta(days=33)
            )
            assert mapped.subscription.status == BillingSubscriptionStatus.trialing
        stored = store.get_billing_subscription("dodo", "sub-paid")
        assert stored is not None and stored.status == BillingSubscriptionStatus.active and stored.trial_end is None


@pytest.mark.asyncio
async def test_stripe_trial_invoice_records_without_grant_then_paid_invoice_grants_once(pg_database_url, pg_store):
    credits = CreditsService(store=pg_store)
    credits.catalog.publish_and_activate(_catalog())
    subject = str(uuid4())
    start = (datetime.now(UTC) - timedelta(days=15, hours=3)).replace(microsecond=0)
    trial_end = start + timedelta(days=14)
    with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as store:
        billing = BillingService(store, provisioning=credits)
        intent = billing.create_or_get_checkout_intent(
            CheckoutIntentCreate(
                subject_id=subject,
                provider="stripe",
                operation_key="stripe-trial-checkout",
                checkout_kind="subscription",
                product_key="cycle_grant_monthly",
                request_digest="34" * 32,
                expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
            )
        )
        stripe = MagicMock()
        stripe.v1.subscriptions.retrieve_async = AsyncMock()

        async def invoice(event_id, invoice_id, occurred, status, amount, period_start, reason):
            stripe.v1.subscriptions.retrieve_async.return_value = {
                "id": "sub-stripe-trial",
                "status": status,
                "trial_end": int(trial_end.timestamp()),
                "items": {
                    "data": [
                        {
                            "current_period_start": int(period_start.timestamp()),
                            "current_period_end": int((period_start + timedelta(days=30)).timestamp()),
                            "price": {"id": "price_cycle_grant_5000"},
                        }
                    ]
                },
            }
            await handle_stripe_billing_event(
                "invoice.paid",
                event_id,
                {
                    "id": invoice_id,
                    "subscription": "sub-stripe-trial",
                    "billing_reason": reason,
                    "amount_paid": amount,
                    "amount_due": amount,
                    "currency": "usd",
                },
                subject,
                {"checkout_intent_id": intent.id},
                billing,
                stripe,
                event_created=occurred.timestamp(),
            )

        await invoice(
            "stripe-trial-invoice",
            "in-trial",
            start + timedelta(seconds=1),
            "trialing",
            0,
            start,
            "subscription_create",
        )
        subscription = store.get_billing_subscription("stripe", "sub-stripe-trial")
        assert subscription is not None and subscription.status == BillingSubscriptionStatus.trialing
        assert credits.get_balance(subject).balance == 0
        allowance = credits.check_allowance(subject)
        assert allowance is not None and (allowance.allowance_total, allowance.allowance_remaining) == (100, 100)
        saved_intent = billing.get_checkout_intent(intent.id, subject)
        assert saved_intent is not None and saved_intent.status == "completed"
        invoices = store.list_billing_invoices(subject).items
        assert [(row.provider_invoice_id, row.amount_paid_minor, row.status) for row in invoices] == [
            ("in-trial", 0, "paid")
        ]

        await invoice(
            "stripe-paid-invoice",
            "in-paid",
            trial_end + timedelta(hours=1),
            "active",
            5000,
            trial_end,
            "subscription_cycle",
        )
        await invoice(
            "stripe-paid-invoice",
            "in-paid",
            trial_end + timedelta(hours=1),
            "active",
            5000,
            trial_end,
            "subscription_cycle",
        )
        # A late trial invoice must neither restore trial status nor post a grant.
        await invoice(
            "stripe-late-trial-invoice",
            "in-trial",
            start + timedelta(seconds=2),
            "trialing",
            0,
            start,
            "subscription_create",
        )
        subscription = store.get_billing_subscription("stripe", "sub-stripe-trial")
        assert subscription is not None and subscription.status == BillingSubscriptionStatus.active
        assert credits.get_balance(subject).balance == 5000
        assert {row.provider_invoice_id for row in store.list_billing_invoices(subject).items} == {
            "in-trial",
            "in-paid",
        }
        with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
            cur.execute("SELECT count(*) FROM bursar.billing_credit_grants WHERE subject_id = %s", (subject,))
            assert cur.fetchone() == (1,)

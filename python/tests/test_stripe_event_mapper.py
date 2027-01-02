"""Coverage for current Stripe webhook object shapes and lifecycle events."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from stripe import StripeClient

from bursar.billing.types import BillingEventResult
from bursar.providers.stripe.event_mapper import handle_stripe_billing_event

STRIPE_EVENT_CREATED = 1_767_225_600


def subscription_fixture() -> dict:
    return {
        "id": "sub_1",
        "customer": "cus_1",
        "status": "active",
        "cancel_at_period_end": False,
        "metadata": {"bursar_account_id": "u1"},
        "trial_end": None,
        "cancel_at": None,
        "ended_at": None,
        "items": {
            "data": [
                {
                    "id": "si_1",
                    "current_period_start": 1_764_547_200,
                    "current_period_end": 1_767_225_600,
                    "price": {"id": "price_pro", "product": "prod_pro"},
                }
            ]
        },
    }


def stripe_client(
    *,
    checkout_retrieve: AsyncMock | None = None,
    subscription_retrieve: AsyncMock | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        v1=SimpleNamespace(
            checkout=SimpleNamespace(
                sessions=SimpleNamespace(
                    retrieve_async=checkout_retrieve
                    or AsyncMock(
                        return_value={
                            "line_items": {
                                "data": [
                                    {
                                        "price": {
                                            "id": "price_topup",
                                            "product": "prod_topup",
                                        }
                                    }
                                ]
                            }
                        }
                    )
                )
            ),
            subscriptions=SimpleNamespace(
                retrieve_async=subscription_retrieve or AsyncMock(return_value=subscription_fixture())
            ),
        )
    )


@pytest.fixture
def sink() -> MagicMock:
    value = MagicMock()
    value.ingest_billing_event.return_value = BillingEventResult(handled=True)
    return value


async def emit(
    event_type: str,
    data: dict,
    sink: MagicMock,
    stripe: SimpleNamespace,
    *,
    event_id: str | None = None,
) -> None:
    await handle_stripe_billing_event(
        event_type,
        event_id or f"evt_{event_type}",
        data,
        None,
        {},
        sink,
        cast(StripeClient, stripe),
        event_created=STRIPE_EVENT_CREATED,
    )


@pytest.mark.asyncio
async def test_official_subscription_lifecycle_event_set(sink: MagicMock) -> None:
    stripe = stripe_client()
    lifecycle = [
        ("customer.subscription.created", "subscription.created", "active"),
        ("customer.subscription.paused", "subscription.paused", "paused"),
        ("customer.subscription.resumed", "subscription.resumed", "active"),
        ("customer.subscription.trial_will_end", "subscription.trial_will_end", "trialing"),
    ]

    for provider_event, billing_event, status in lifecycle:
        await emit(provider_event, {**subscription_fixture(), "status": status}, sink, stripe)
        event = sink.ingest_billing_event.call_args.args[0]
        assert event.event_type == billing_event
        assert event.account_id == "u1"
        assert event.customer.provider_customer_id == "cus_1"
        assert event.subscription.provider_subscription_id == "sub_1"
        assert event.subscription.status == status
        assert event.subscription.refs.price_id == "price_pro"
        assert event.subscription.refs.product_id == "prod_pro"


@pytest.mark.parametrize(
    ("event_type", "status", "expected"),
    [
        ("customer.subscription.updated", "active", "subscription.cancellation_scheduled"),
        ("customer.subscription.updated", "canceled", "subscription.canceled"),
        ("customer.subscription.deleted", "active", "subscription.canceled"),
    ],
)
@pytest.mark.asyncio
async def test_subscription_cancellation_mapping(sink: MagicMock, event_type: str, status: str, expected: str) -> None:
    subscription = {**subscription_fixture(), "status": status, "cancel_at_period_end": True}
    await emit(event_type, subscription, sink, stripe_client())
    event = sink.ingest_billing_event.call_args.args[0]
    assert event.event_type == expected
    if event_type == "customer.subscription.deleted":
        assert event.subscription.status == "canceled"
        assert event.subscription.ended_at == event.occurred_at


@pytest.mark.asyncio
async def test_current_subscription_periods_and_invoice_parent_references(sink: MagicMock) -> None:
    subscription = subscription_fixture()
    stripe = stripe_client(
        subscription_retrieve=AsyncMock(
            return_value={
                **subscription,
                "metadata": {**subscription["metadata"], "checkout_intent_id": "intent-from-subscription"},
            }
        )
    )

    await emit("customer.subscription.updated", subscription, sink, stripe)
    await emit(
        "customer.subscription.deleted",
        {**subscription, "status": "canceled", "ended_at": STRIPE_EVENT_CREATED},
        sink,
        stripe,
    )
    await emit(
        "invoice.paid",
        {
            "id": "in_1",
            "parent": {
                "type": "subscription_details",
                "subscription_details": {
                    "subscription": "sub_1",
                    "metadata": {"bursar_account_id": "u1", "source": "subscription"},
                },
            },
            "customer": "cus_1",
            "metadata": {"invoice_key": "invoice_value"},
            "amount_paid": 1000,
            "amount_due": 1000,
            "currency": "usd",
            "period_start": 1_764_547_200,
            "period_end": 1_767_225_600,
        },
        sink,
        stripe,
    )

    events = [call.args[0] for call in sink.ingest_billing_event.call_args_list]
    assert [event.event_type for event in events] == [
        "subscription.updated",
        "subscription.canceled",
        "invoice.paid",
    ]
    assert "payment" not in events[2].model_fields_set
    assert events[0].subscription.period_start == "2025-12-01T00:00:00+00:00"
    assert events[0].subscription.period_end == "2026-01-01T00:00:00+00:00"
    assert events[0].subscription.refs.price_id == "price_pro"
    assert events[0].subscription.refs.product_id == "prod_pro"
    assert events[2].account_id == "u1"
    assert events[2].metadata == {
        "bursar_account_id": "u1",
        "source": "subscription",
        "invoice_key": "invoice_value",
        "checkout_intent_id": "intent-from-subscription",
    }
    assert events[2].invoice.provider_invoice_id == "in_1"
    assert events[2].invoice.currency == "USD"


@pytest.mark.asyncio
async def test_delayed_checkout_events_wait_and_separate_tax(sink: MagicMock) -> None:
    checkout_retrieve = AsyncMock(
        return_value={"line_items": {"data": [{"price": {"id": "price_topup", "product": "prod_topup"}}]}}
    )
    stripe = stripe_client(checkout_retrieve=checkout_retrieve)
    session = {
        "id": "cs_1",
        "client_reference_id": "u1",
        "mode": "payment",
        "customer": "cus_1",
        "customer_details": {"email": "u1@example.com"},
        "payment_intent": "pi_1",
        "amount_subtotal": 1000,
        "amount_total": 1180,
        "total_details": {"amount_tax": 180},
        "currency": "usd",
        "metadata": {"checkout_intent_id": "intent_1"},
    }

    await emit(
        "checkout.session.completed",
        {**session, "payment_status": "unpaid"},
        sink,
        stripe,
    )
    sink.ingest_billing_event.assert_not_called()
    checkout_retrieve.assert_not_awaited()

    await emit(
        "checkout.session.async_payment_succeeded",
        {**session, "payment_status": "paid"},
        sink,
        stripe,
    )
    succeeded = sink.ingest_billing_event.call_args_list[0].args[0]
    assert succeeded.event_type == "payment.succeeded"
    assert "subscription" not in succeeded.model_fields_set
    assert succeeded.account_id == "u1"
    assert succeeded.customer.provider_customer_id == "cus_1"
    assert succeeded.customer.email == "u1@example.com"
    assert succeeded.metadata == {"checkout_intent_id": "intent_1"}
    assert succeeded.payment.provider_payment_id == "pi_1"
    assert succeeded.payment.amount_minor == 1000
    assert succeeded.payment.tax_minor == 180
    assert succeeded.payment.currency == "USD"
    assert succeeded.payment.refs.price_id == "price_topup"
    assert succeeded.payment.refs.product_id == "prod_topup"

    await emit(
        "checkout.session.async_payment_failed",
        {
            **session,
            "id": "cs_2",
            "payment_intent": "pi_2",
            "payment_status": "unpaid",
        },
        sink,
        stripe,
    )
    failed = sink.ingest_billing_event.call_args_list[1].args[0]
    assert failed.event_type == "payment.failed"
    assert failed.payment.provider_payment_id == "pi_2"
    assert failed.payment.status == "failed"


@pytest.mark.asyncio
async def test_async_checkout_failure_preserves_subscription_and_payment(sink: MagicMock) -> None:
    stripe = stripe_client()
    session = {
        "id": "cs_1",
        "mode": "subscription",
        "payment_status": "unpaid",
        "subscription": "sub_1",
        "payment_intent": "pi_1",
        "amount_total": 3239,
        "total_details": {"amount_tax": 240},
        "currency": "usd",
    }
    await emit("checkout.session.async_payment_failed", session, sink, stripe)
    stripe.v1.checkout.sessions.retrieve_async.assert_awaited_once()
    stripe.v1.subscriptions.retrieve_async.assert_awaited_once_with("sub_1")
    sink.ingest_billing_event.assert_called_once()
    event = sink.ingest_billing_event.call_args.args[0]
    assert event.event_type == "payment.failed"
    assert event.payment.provider_payment_id == "pi_1"
    assert event.payment.amount_minor == 2999
    assert event.subscription.provider_subscription_id == "sub_1"


@pytest.mark.asyncio
async def test_subscription_checkout_and_expiration_use_current_shapes(sink: MagicMock) -> None:
    stripe = stripe_client()
    await emit(
        "checkout.session.completed",
        {
            "id": "cs_sub",
            "client_reference_id": "u1",
            "mode": "subscription",
            "payment_status": "paid",
            "subscription": "sub_1",
            "customer": "cus_1",
            "metadata": {"plan_slug": "pro", "checkout_intent_id": "intent_sub"},
        },
        sink,
        stripe,
    )
    await emit(
        "checkout.session.expired",
        {
            "id": "cs_expired",
            "client_reference_id": "u1",
            "customer": "cus_1",
            "metadata": {"checkout_intent_id": "intent_expired"},
        },
        sink,
        stripe,
    )

    completed, expired = [call.args[0] for call in sink.ingest_billing_event.call_args_list]
    assert completed.event_type == "checkout.completed"
    assert completed.subscription.provider_subscription_id == "sub_1"
    assert completed.subscription.period_start == "2025-12-01T00:00:00+00:00"
    assert completed.subscription.period_end == "2026-01-01T00:00:00+00:00"
    assert completed.subscription.refs.price_id == "price_pro"
    assert completed.subscription.refs.product_id == "prod_pro"
    assert completed.metadata["checkout_intent_id"] == "intent_sub"
    assert expired.event_type == "checkout.expired"
    assert expired.metadata == {"checkout_intent_id": "intent_expired"}


@pytest.mark.asyncio
async def test_failed_invoice_maps_to_canonical_failed_payment(sink: MagicMock) -> None:
    await emit(
        "invoice.payment_failed",
        {
            "id": "in_failed",
            "parent": {
                "type": "subscription_details",
                "subscription_details": {
                    "subscription": "sub_1",
                    "metadata": {"bursar_account_id": "u1"},
                },
            },
            "customer": "cus_1",
            "subtotal": 1000,
            "amount_paid": 0,
            "amount_due": 1180,
            "total_taxes": [{"amount": 180}],
            "currency": "usd",
            "payments": {
                "data": [
                    {
                        "payment": {
                            "type": "payment_intent",
                            "payment_intent": "pi_failed",
                        }
                    }
                ]
            },
        },
        sink,
        stripe_client(),
    )
    event = sink.ingest_billing_event.call_args.args[0]
    assert event.event_type == "payment.failed"
    assert event.payment.provider_payment_id == "pi_failed"
    assert event.payment.amount_minor == 1000
    assert event.payment.tax_minor == 180
    assert event.payment.currency == "USD"
    assert event.payment.refs.price_id == "price_pro"
    assert event.invoice.provider_invoice_id == "in_failed"


@pytest.mark.asyncio
async def test_failed_invoice_without_payment_intent_does_not_invent_payment(sink: MagicMock) -> None:
    await emit(
        "invoice.payment_failed",
        {
            "id": "in_unexpanded",
            "parent": {"type": "subscription_details", "subscription_details": {"subscription": "sub_1"}},
            "customer": "cus_1",
            "amount_paid": 0,
            "amount_due": 1000,
            "currency": "usd",
            "billing_reason": "subscription_cycle",
        },
        sink,
        stripe_client(),
    )
    event = sink.ingest_billing_event.call_args.args[0]
    assert event.event_type == "invoice.payment_failed"
    assert event.invoice.provider_invoice_id == "in_unexpanded"
    assert event.payment is None
    assert event.subscription.cycle_payment is True


@pytest.mark.asyncio
async def test_stripe_retrieval_failure_propagates_for_webhook_retry(sink: MagicMock) -> None:
    error = RuntimeError("Stripe temporarily unavailable")
    stripe = stripe_client(checkout_retrieve=AsyncMock(side_effect=error))

    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        await emit(
            "checkout.session.completed",
            {
                "id": "cs_retry",
                "mode": "payment",
                "payment_status": "paid",
                "payment_intent": "pi_retry",
                "amount_subtotal": 1000,
                "amount_total": 1000,
                "currency": "usd",
            },
            sink,
            stripe,
        )
    sink.ingest_billing_event.assert_not_called()


@pytest.mark.parametrize(
    ("provider_event", "provider_status", "expected_event", "expected_status"),
    [
        ("payment_intent.succeeded", "succeeded", "payment.succeeded", "succeeded"),
        (
            "payment_intent.payment_failed",
            "requires_payment_method",
            "payment.failed",
            "failed",
        ),
        ("payment_intent.canceled", "canceled", "payment.failed", "canceled"),
    ],
)
@pytest.mark.asyncio
async def test_payment_intent_event_uses_webhook_type_for_outcome(
    provider_event: str,
    provider_status: str,
    expected_event: str,
    expected_status: str,
    sink: MagicMock,
) -> None:
    await emit(
        provider_event,
        {
            "id": f"pi_{expected_status}",
            "amount": 500,
            "currency": "usd",
            "status": provider_status,
            "metadata": {
                "auto_recharge_attempt_id": "attempt_1",
                "bursar_account_id": "u1",
                "price_id": "price_topup",
            },
        },
        sink,
        SimpleNamespace(),
    )
    event = sink.ingest_billing_event.call_args.args[0]
    assert event.event_type == expected_event
    assert event.payment.status == expected_status
    assert event.payment.refs.price_id == "price_topup"
    assert event.metadata["auto_recharge_attempt_id"] == "attempt_1"
    assert event.metadata["bursar_account_id"] == "u1"


@pytest.mark.asyncio
async def test_stripe_dispute_creation_and_closure(sink: MagicMock) -> None:
    dispute = {
        "id": "dp_1",
        "payment_intent": "pi_1",
        "charge": "ch_1",
        "status": "needs_response",
        "reason": "fraudulent",
        "metadata": {"bursar_account_id": "u1"},
    }
    await emit("charge.dispute.created", dispute, sink, SimpleNamespace())
    await emit("charge.dispute.closed", {**dispute, "status": "won"}, sink, SimpleNamespace())

    created, closed = [call.args[0] for call in sink.ingest_billing_event.call_args_list]
    assert created.event_type == "dispute.created"
    assert created.account_id == "u1"
    assert created.dispute.provider_dispute_id == "dp_1"
    assert created.dispute.provider_payment_id == "pi_1"
    assert created.dispute.status == "needs_response"
    assert created.dispute.reason == "fraudulent"
    assert closed.event_type == "dispute.closed"
    assert closed.dispute.provider_dispute_id == "dp_1"
    assert closed.dispute.status == "won"


@pytest.mark.parametrize(
    ("provider_event", "provider_status", "expected_event", "expected_status"),
    [
        ("refund.created", "pending", "refund.created", "pending"),
        ("refund.updated", "succeeded", "refund.updated", "succeeded"),
        ("refund.failed", "pending", "refund.failed", "failed"),
    ],
)
@pytest.mark.asyncio
async def test_refund_event_preserves_lifecycle_state(
    provider_event: str,
    provider_status: str,
    expected_event: str,
    expected_status: str,
    sink: MagicMock,
) -> None:
    await emit(
        provider_event,
        {
            "id": f"re_{expected_status}",
            "payment_intent": "pi_1",
            "amount": 500,
            "currency": "usd",
            "status": provider_status,
            "metadata": {"bursar_account_id": "u1"},
        },
        sink,
        SimpleNamespace(),
    )
    event = sink.ingest_billing_event.call_args.args[0]
    assert event.event_type == expected_event
    assert event.refund.status == expected_status


@pytest.mark.asyncio
async def test_unknown_stripe_event_is_ignored(sink: MagicMock) -> None:
    await emit("charge.succeeded", {}, sink, SimpleNamespace())
    sink.ingest_billing_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,expected",
    [
        ("subscription_create", True),
        ("subscription_cycle", True),
        ("subscription_update", False),
        ("threshold", False),
        ("manual", False),
        (None, False),
        ("future", False),
    ],
)
async def test_invoice_cycle_classification(sink: MagicMock, reason: object, expected: bool) -> None:
    invoice = {
        "id": "in_cycle",
        "subscription": "sub_1",
        "customer": "cus_1",
        "amount_paid": 100,
        "amount_due": 100,
        "currency": "usd",
        "billing_reason": reason,
    }
    await emit("invoice.paid", invoice, sink, stripe_client())
    assert sink.ingest_billing_event.call_args.args[0].subscription.cycle_payment is expected
    del invoice["billing_reason"]
    await emit("invoice.paid", invoice, sink, stripe_client())
    assert sink.ingest_billing_event.call_args.args[0].subscription.cycle_payment is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "line_fields", "error"),
    [
        ({}, {}, "mode"),
        ({"mode": "unknown"}, {}, "mode"),
        ({"mode": "subscription"}, {}, "subscription ID"),
        ({"mode": "subscription", "subscription": "   "}, {}, "subscription ID"),
        ({"mode": "subscription", "subscription": "sub_1"}, {}, "payment status"),
        ({"mode": "payment", "payment_status": "unpaid"}, {}, "payment status"),
        ({"mode": "payment", "payment_status": "no_payment_required"}, {}, "payment status"),
        ({"mode": "payment"}, {}, "payment status"),
        ({"mode": "payment", "payment_status": "paid"}, {"amount_discount": 1}, "discounts"),
    ],
)
async def test_checkout_rejects_ambiguous_success(sink: MagicMock, fields: dict, line_fields: dict, error: str) -> None:
    stripe = stripe_client(
        checkout_retrieve=AsyncMock(
            return_value={"line_items": {"data": [{**line_fields, "price": {"id": "price_1"}}]}}
        )
    )
    with pytest.raises(ValueError, match=error):
        await emit(
            "checkout.session.async_payment_succeeded",
            {"id": "cs_bad", "amount_total": 100, "currency": "usd", **fields},
            sink,
            stripe,
        )
    sink.ingest_billing_event.assert_not_called()


@pytest.mark.asyncio
async def test_setup_checkout_is_ignored(sink: MagicMock) -> None:
    retrieve = AsyncMock()
    await emit(
        "checkout.session.completed",
        {"id": "cs_setup", "mode": "setup"},
        sink,
        stripe_client(checkout_retrieve=retrieve),
    )
    retrieve.assert_not_awaited()
    sink.ingest_billing_event.assert_not_called()


@pytest.mark.asyncio
async def test_trial_and_expiration_do_not_fetch_checkout_lines(sink: MagicMock) -> None:
    retrieve = AsyncMock()
    stripe = stripe_client(checkout_retrieve=retrieve)
    await emit("checkout.session.expired", {"id": "cs_setup", "mode": "setup"}, sink, stripe)
    await emit(
        "checkout.session.completed",
        {"id": "cs_trial", "mode": "subscription", "subscription": "sub_1", "payment_status": "no_payment_required"},
        sink,
        stripe,
    )
    for mode in ("payment", "subscription"):
        await emit("checkout.session.expired", {"id": f"cs_{mode}", "mode": mode}, sink, stripe)
    assert [call.args[0].event_type.value for call in sink.ingest_billing_event.call_args_list] == [
        "checkout.completed",
        "checkout.expired",
        "checkout.expired",
    ]
    retrieve.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkout_records_charged_amount_excluding_tax(sink: MagicMock) -> None:
    await emit(
        "checkout.session.async_payment_succeeded",
        {
            "id": "cs_discount",
            "mode": "payment",
            "payment_status": "paid",
            "payment_intent": "pi_1",
            "amount_subtotal": 1000,
            "amount_total": 660,
            "total_details": {"amount_tax": 60},
            "currency": "usd",
        },
        sink,
        stripe_client(),
    )
    payment = sink.ingest_billing_event.call_args.args[0].payment
    assert (payment.amount_minor, payment.tax_minor) == (600, 60)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("line_items", "details", "total", "error"),
    [
        ({"data": [{"price": {"id": "a"}}, {"price": {"id": "b"}}]}, {}, 100, "line item"),
        ({"data": [], "has_more": True}, {}, 100, "line item"),
        ({"data": []}, {"amount_shipping": 1}, 100, "shipping"),
        ({"data": []}, {"amount_discount": 100}, 100, "discounts"),
        ({"data": []}, {}, 100, "expanded line item"),
        ({"data": [{"price": {"id": "a"}}]}, {"amount_tax": 101}, 100, "tax must not exceed"),
        ({"data": [{"price": {"id": "a"}}]}, {"amount_tax": False}, 100, "amount_tax"),
        ({"data": [{"price": {"id": "a"}}]}, {}, None, "amount_total"),
    ],
)
async def test_checkout_rejects_ambiguous_or_invalid_amounts(
    sink: MagicMock, line_items: dict, details: dict, total: object, error: str
) -> None:
    stripe = stripe_client(checkout_retrieve=AsyncMock(return_value={"line_items": line_items}))
    with pytest.raises(ValueError, match=error):
        await emit(
            "checkout.session.async_payment_succeeded",
            {
                "id": "cs_bad",
                "mode": "payment",
                "payment_status": "paid",
                "amount_total": total,
                "total_details": details,
                "currency": "usd",
            },
            sink,
            stripe,
        )
    sink.ingest_billing_event.assert_not_called()


@pytest.mark.asyncio
async def test_failed_subscription_checkout_can_have_discount(sink: MagicMock) -> None:
    await emit(
        "checkout.session.async_payment_failed",
        {
            "id": "cs_failed",
            "mode": "subscription",
            "amount_total": 100,
            "total_details": {"amount_discount": 10},
            "currency": "usd",
        },
        sink,
        stripe_client(),
    )
    assert sink.ingest_billing_event.call_args.args[0].event_type.value == "payment.failed"


@pytest.mark.asyncio
async def test_unknown_subscription_status_is_rejected(sink: MagicMock) -> None:
    with pytest.raises(ValueError, match="subscription status"):
        await emit(
            "customer.subscription.updated", {**subscription_fixture(), "status": "invalid"}, sink, stripe_client()
        )
    sink.ingest_billing_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payments",
    [
        {"data": [{"payment": {"payment_intent": "pi_1"}}, {"payment": {"payment_intent": "pi_2"}}]},
        {"data": [{"payment": {"payment_intent": "pi_1"}}], "has_more": True},
        {"data": [{"payment": {"payment_intent": {"id": 42}}}]},
    ],
)
async def test_failed_invoice_ambiguous_payment_keeps_invoice_identity(sink: MagicMock, payments: dict) -> None:
    await emit(
        "invoice.payment_failed",
        {
            "id": "in_1",
            "subscription": "sub_1",
            "amount_paid": 0,
            "amount_due": 100,
            "currency": "usd",
            "payments": payments,
        },
        sink,
        stripe_client(),
    )
    event = sink.ingest_billing_event.call_args.args[0]
    assert event.event_type == "invoice.payment_failed"
    assert event.invoice.provider_invoice_id == "in_1"
    assert event.payment is None


@pytest.mark.parametrize("amount", [False, -1, 0.5, None])
def test_invoice_tax_rejects_invalid_components(amount: object) -> None:
    from bursar.providers.stripe.event_mapper import _invoice_tax_minor

    with pytest.raises(ValueError, match=r"Stripe invoice\.total_taxes\.amount"):
        _invoice_tax_minor({"total_taxes": [{"amount": amount}]})


def test_invoice_tax_accepts_exact_components() -> None:
    from bursar.providers.stripe.event_mapper import _invoice_tax_minor

    assert _invoice_tax_minor({"total_taxes": [{"amount": 30}, {"amount": "20"}]}) == 50

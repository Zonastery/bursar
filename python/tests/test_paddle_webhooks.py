"""Paddle notification verification, identity, delayed delivery and financial mappings."""

from __future__ import annotations

import hmac
import json
import secrets
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bursar.billing.billing_service import BillingService
from bursar.billing.types import BillingEventResult
from bursar.errors import StoreUnavailableError
from bursar.providers import PaddleProvider, WebhookRequest

SECRET = secrets.token_hex(32)
PERIOD = {"starts_at": "2026-02-13T10:00:00Z", "ends_at": "2026-03-13T10:00:00Z"}
CYCLE = {"interval": "month", "frequency": 1}


@pytest.fixture
def event():
    return json.loads((Path(__file__).parents[2] / "tests/parity/paddle_webhooks.json").read_text())["topup"]


@pytest.fixture
def sink():
    value = Mock()
    value.ingest_billing_event.return_value = BillingEventResult(handled=True)
    return value


def _provider(sink):
    return PaddleProvider(
        get_client=Mock(side_effect=AssertionError("Webhook verification must be local")),
        webhook_secret=SECRET,
        event_sink=sink,
    )


def _signed(event, offset=0):
    body = json.dumps(event, indent=2, ensure_ascii=False)
    timestamp = int(time.time()) + offset
    digest = hmac.digest(SECRET.encode(), f"{timestamp}:{body}".encode(), "sha256").hex()
    return WebhookRequest(raw_body=body, headers={"pAdDlE-sIgNaTuRe": f"ts={timestamp};h1={digest}"})


async def _map(sink, event):
    result = await _provider(sink).handle_webhook(_signed(event))
    assert result.received and not result.retryable
    assert result.event_type == event["event_type"] and result.event_id == event["event_id"]
    return sink.ingest_billing_event.call_args.args[0]


async def test_original_body_rotation_and_stable_event_id(sink, event):
    custom = event["data"]["custom_data"]
    custom.update(note="你好", paddle_transaction_id="txn_forged", auto_recharge_attempt_id="fake")
    request = _signed(event)
    request.headers["pAdDlE-sIgNaTuRe"] = request.headers["pAdDlE-sIgNaTuRe"].replace(";h1=", f";h1={'0' * 64}; h1=")
    result = await _provider(sink).handle_webhook(request)
    assert result.received and result.event_id == event["event_id"]
    mapped = sink.ingest_billing_event.call_args.args[0]
    assert mapped.event_id == event["event_id"] != event["notification_id"]
    assert mapped.payment.provider_payment_id == event["data"]["id"]
    assert mapped.customer.provider_customer_id == event["data"]["customer_id"]
    assert mapped.account_id == custom["bursar_account_id"]
    assert mapped.metadata["paddle_transaction_id"] == event["data"]["id"]
    assert "auto_recharge_attempt_id" not in mapped.metadata
    assert mapped.metadata["note"] == "你好"
    assert mapped.event_type == "payment.succeeded" and mapped.payment.purpose == "credit_topup"
    assert (mapped.payment.amount_minor, mapped.payment.tax_minor, mapped.payment.currency) == (1000, 200, "USD")
    assert mapped.payment.refs.price_id == event["data"]["items"][0]["price"]["id"]


@pytest.mark.parametrize("extra", [";ts=1", ";h1=bad", ";unexpected", ";"])
async def test_rejects_malformed_fields_alongside_a_valid_signature(sink, event, extra):
    request = _signed(event)
    request.headers["pAdDlE-sIgNaTuRe"] += extra
    assert not (await _provider(sink).handle_webhook(request)).received
    sink.ingest_billing_event.assert_not_called()


async def test_verification_fails_closed_before_parsing(sink, event, monkeypatch):
    monkeypatch.setenv("TEST_MODE", "1")
    modified = _signed(event)
    modified.raw_body += " "
    duplicate = _signed(event)
    duplicate.headers["Paddle-Signature"] = next(iter(duplicate.headers.values()))
    for req in (
        _signed(event, -60),
        _signed(event, 60),
        modified,
        duplicate,
        WebhookRequest(raw_body="bad json", headers={}),
        WebhookRequest(raw_body="{}", headers={"Paddle-Signature": "ts=no;h1=invalid"}),
    ):
        result = await _provider(sink).handle_webhook(req)
        assert not result.received and not result.retryable
        assert result.event_id is None
    sink.ingest_billing_event.assert_not_called()


@pytest.mark.parametrize(
    "origin",
    ["subscription_recurring", "subscription_update", "subscription_charge", "subscription_payment_method_change"],
)
async def test_receipt_origins_exclude_inherited_checkout_identity(sink, event, origin):
    data = event["data"]
    data.update(origin=origin, subscription_id="sub_123", billing_period=PERIOD)
    data["items"][0]["price"]["billing_cycle"] = CYCLE
    if origin != "subscription_recurring":
        data["items"] *= 2
    mapped = await _map(sink, event)
    assert mapped.account_id is None and mapped.metadata is None
    assert mapped.payment.purpose == "subscription"
    assert mapped.subscription.cycle_payment == (origin == "subscription_recurring")
    if origin == "subscription_recurring":
        assert mapped.subscription.period_start == "2026-02-13T10:00:00+00:00"
    else:
        assert mapped.subscription.refs is None and mapped.subscription.period_start is None


async def test_failed_initial_subscription_and_trial_are_not_topups(sink, event):
    data = event["data"]
    data["items"][0]["price"]["billing_cycle"] = CYCLE
    event["event_type"] = "transaction.payment_failed"
    data["status"] = "ready"
    mapped = await _map(sink, event)
    assert mapped.subscription is None and mapped.payment.purpose == "subscription"
    assert mapped.event_type == "payment.failed"
    event["event_type"] = "transaction.completed"
    data["status"] = "completed"
    with pytest.raises(ValueError, match="subscription_id"):
        await _map(sink, event)
    data["subscription_id"] = "sub_1"
    data["details"]["totals"].update(total="0", tax="0")
    assert not (await _map(sink, event)).subscription.cycle_payment
    event["event_type"] = "transaction.canceled"
    assert (await _map(sink, event)).event_type == "checkout.expired"


async def test_ignore_unsigned_identity_sources_and_non_receipts(sink, event):
    for kind, origin in (
        ("transaction.completed", "web"),
        ("transaction.paid", "api"),
        ("customer.created", "api"),
        ("transaction.canceled", "subscription_recurring"),
    ):
        event["event_type"] = kind
        event["data"]["origin"] = origin
        assert (await _provider(sink).handle_webhook(_signed(event))).received
    sink.ingest_billing_event.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"),
    [("tax", "10000"), ("currency_code", "EUR"), ("total", "1.50"), ("total", "9007199254740992"), ("total", True)],
)
async def test_reject_inconsistent_amounts(sink, event, field, value):
    event["data"]["details"]["totals"][field] = value
    with pytest.raises(ValueError, match="Paddle"):
        await _map(sink, event)
    sink.ingest_billing_event.assert_not_called()


async def test_ambiguous_checkout_and_missing_identity_fail_closed(sink, event):
    data = event["data"]
    data["items"] *= 2
    with pytest.raises(ValueError, match="exactly one price"):
        await _map(sink, event)
    data["items"].pop()
    del data["custom_data"]["checkout_intent_id"]
    with pytest.raises(ValueError, match="checkout_intent_id"):
        await _map(sink, event)
    sink.ingest_billing_event.assert_not_called()


@pytest.mark.parametrize(
    ("kind", "status", "expected"),
    [
        ("created", "trialing", "created"),
        ("activated", "active", "activated"),
        ("trialing", "trialing", "updated"),
        ("updated", "active", "updated"),
        ("past_due", "past_due", "updated"),
        ("paused", "paused", "paused"),
        ("resumed", "active", "resumed"),
        ("canceled", "canceled", "canceled"),
    ],
)
async def test_subscriptions_keep_checkout_metadata_only_on_create(sink, event, kind, status, expected):
    event["event_type"] = "subscription." + kind
    data = event["data"]
    data.update(
        id="sub_one",
        transaction_id="txn_one",
        status=status,
        billing_cycle=CYCLE,
        current_billing_period=PERIOD,
        scheduled_change={"action": "cancel", "effective_at": PERIOD["ends_at"]} if kind == "updated" else None,
    )
    mapped = await _map(sink, event)
    assert mapped.event_type == "subscription." + expected
    assert mapped.subscription.status == status
    assert mapped.subscription.interval == "month" and mapped.subscription.interval_count == 1
    assert mapped.subscription.cancel_at_period_end == (kind == "updated")
    assert bool(mapped.subscription.trial_end) == (status == "trialing")
    if kind == "created":
        assert mapped.metadata["paddle_transaction_id"] == "txn_one"
    else:
        assert mapped.account_id is None and mapped.metadata is None


@pytest.mark.parametrize(
    ("action", "status", "expected"),
    [
        ("refund", "pending_approval", "pending"),
        ("refund", "approved", "succeeded"),
        ("refund", "rejected", "failed"),
        ("chargeback_warning", "approved", "needs_response"),
        ("chargeback", "approved", "lost"),
        ("chargeback_reverse", "approved", "won"),
        ("chargeback_warning_reverse", "approved", "won"),
        ("chargeback", "reversed", "won"),
    ],
)
async def test_adjustments_link_to_the_original_transaction(sink, event, action, status, expected):
    event.update(
        event_type="adjustment.updated",
        data={
            "action": action,
            "status": status,
            "transaction_id": "txn_one",
            "id": "adj_one",
            "totals": {"total": "600"},
            "currency_code": "USD",
        },
    )
    mapped = await _map(sink, event)
    info = mapped.refund or mapped.dispute
    assert info.provider_payment_id == "txn_one" and info.status == expected
    if action == "refund":
        assert info.amount_minor == 600 and info.provider_refund_id == "adj_one"
    else:
        assert info.provider_dispute_id == "txn_one"


async def test_checkout_identity_and_lifecycle_are_verified_before_claim(sink, event):
    store = Mock()
    billing = BillingService(store)
    mapped = await _map(sink, event)
    store.checkout_session_matches.return_value = False
    with pytest.raises(StoreUnavailableError):
        await _provider(billing).handle_webhook(_signed(event))
    store.checkout_session_matches.assert_called_once_with(
        mapped.metadata["checkout_intent_id"], mapped.account_id, "paddle", mapped.payment.provider_payment_id
    )
    assert billing.ingest_billing_event(mapped.model_copy(update={"account_id": "bad"})).error == "invalid_request"
    store.checkout_session_matches.assert_called_once()
    store.get_billing_subscription.return_value = None
    event["data"].update(origin="subscription_recurring", subscription_id="sub_one")
    with pytest.raises(StoreUnavailableError):
        await _provider(billing).handle_webhook(_signed(event))
    store.claim_billing_event.assert_not_called()
    store.get_billing_subscription.return_value = SimpleNamespace(user_id="actual")
    store.claim_billing_event.return_value = SimpleNamespace(status="duplicate")
    await _provider(billing).handle_webhook(_signed(event))
    envelope = store.claim_billing_event.call_args.args[-1]
    assert envelope["accountId"] == "actual" and "metadata" not in envelope


@pytest.mark.parametrize("status", ["failed", "pending", None])
async def test_adjustment_waits_for_settled_payment_before_claim(event, status):
    store = Mock()
    store.get_billing_payment.return_value = SimpleNamespace(status=status, user_id="actual") if status else None
    event.update(
        event_type="adjustment.created",
        data={"action": "chargeback", "transaction_id": "txn_one", "status": "approved"},
    )
    with pytest.raises(StoreUnavailableError) as error:
        await _provider(BillingService(store)).handle_webhook(_signed(event))
    assert error.value.retryable
    store.claim_billing_event.assert_not_called()

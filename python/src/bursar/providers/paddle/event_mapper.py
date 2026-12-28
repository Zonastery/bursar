"""Normalize authenticated Paddle Billing notifications into Bursar events."""

from __future__ import annotations

from typing import Any, Literal

from bursar.billing.contracts import BillingEventSink
from bursar.billing.types import (
    BillingCustomerInfo,
    BillingDisputeInfo,
    BillingEvent,
    BillingEventType,
    BillingPaymentInfo,
    BillingRefundInfo,
    BillingSubscriptionInfo,
    BillingSubscriptionStatus,
    ProviderRef,
)
from bursar.providers._shared import (
    call_billing_event_sink,
    optional_provider_string,
    require_currency,
    require_minor_units,
    require_provider_string,
)

_SUBSCRIPTIONS = {
    "subscription.created": BillingEventType.subscription_created,
    "subscription.activated": BillingEventType.subscription_activated,
    "subscription.trialing": BillingEventType.subscription_updated,
    "subscription.updated": BillingEventType.subscription_updated,
    "subscription.past_due": BillingEventType.subscription_updated,
    "subscription.paused": BillingEventType.subscription_paused,
    "subscription.resumed": BillingEventType.subscription_resumed,
    "subscription.canceled": BillingEventType.subscription_canceled,
}
_TRANSACTIONS = {"transaction.completed", "transaction.payment_failed", "transaction.canceled"}
_SUBSCRIPTION_ORIGINS = {
    "subscription_recurring",
    "subscription_update",
    "subscription_charge",
    "subscription_payment_method_change",
}
_CHARGEBACKS = {"chargeback", "chargeback_warning", "chargeback_reverse", "chargeback_warning_reverse"}


def _object(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Paddle {field} must be an object")
    return value


def _price(data: dict[str, Any]) -> dict[str, Any]:
    items = data.get("items")
    if not isinstance(items, list) or len(items) != 1:
        raise ValueError("Paddle checkout or subscription must identify exactly one price")
    price = _object(_object(items[0], "item").get("price"), "item.price")
    require_provider_string(price.get("id"), "Paddle price.id")
    return price


def _period(value: object) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    period = _object(value, "billing period")
    return (
        require_provider_string(period.get("starts_at"), "Paddle period.starts_at"),
        require_provider_string(period.get("ends_at"), "Paddle period.ends_at"),
    )


def _subscription(data: dict[str, Any]) -> BillingSubscriptionInfo:
    price_id = _price(data)["id"]
    cycle = _object(data.get("billing_cycle"), "billing_cycle")
    scheduled = data.get("scheduled_change")
    cancel = scheduled is not None and _object(scheduled, "scheduled_change").get("action") == "cancel"
    start, end = _period(data.get("current_billing_period"))
    status = BillingSubscriptionStatus(require_provider_string(data.get("status"), "Paddle subscription.status"))
    if status not in {"active", "trialing", "past_due", "paused", "canceled"}:
        raise ValueError("Unsupported Paddle subscription status")
    return BillingSubscriptionInfo(
        provider_subscription_id=require_provider_string(data.get("id"), "Paddle subscription.id"),
        status=status,
        refs=ProviderRef(price_id=price_id),
        interval=cycle["interval"],
        interval_count=require_minor_units(cycle.get("frequency"), "Paddle billing_cycle.frequency", positive=True),
        period_start=start,
        period_end=end,
        trial_end=end if status == BillingSubscriptionStatus.trialing else None,
        cancel_at_period_end=cancel,
        cancel_at=scheduled.get("effective_at") if cancel and scheduled else None,
        ended_at=data.get("canceled_at"),
    )


def _transaction(event_type: str, data: dict[str, Any]) -> dict[str, Any] | None:
    origin = require_provider_string(data.get("origin"), "Paddle origin")
    if origin != "api" and origin not in _SUBSCRIPTION_ORIGINS:
        # In particular, Paddle.js checkouts with origin=web can set arbitrary custom_data.
        return None
    if event_type == "transaction.canceled":
        return {"event_type": BillingEventType.checkout_expired} if origin == "api" else None

    succeeded = event_type == "transaction.completed"
    if succeeded and data.get("status") != "completed":
        raise ValueError("Paddle transaction.completed requires completed status")
    transaction_id = require_provider_string(data.get("id"), "Paddle transaction.id")
    subscription_id = optional_provider_string(data.get("subscription_id"), "Paddle transaction.subscription_id")
    # Update and one-off transactions may contain both credits and charges.
    # They record a receipt only and cannot establish the recurring price.
    regular = origin in {"api", "subscription_recurring"}
    price = _price(data) if regular else None
    refs = ProviderRef(price_id=price["id"]) if price else None
    recurring = origin != "api" or (price is not None and price.get("billing_cycle") is not None)
    if not subscription_id and (origin != "api" or (succeeded and recurring)):
        raise ValueError("Missing Paddle transaction.subscription_id")
    details = _object(data.get("details"), "details")
    totals = _object(details.get("totals"), "details.totals")
    total = require_minor_units(totals.get("total"), "Paddle totals.total")
    tax = require_minor_units(totals.get("tax"), "Paddle totals.tax")
    currency = require_currency(data.get("currency_code"), "Paddle currency_code")
    if tax > total or totals.get("currency_code", currency) != currency:
        raise ValueError("Inconsistent Paddle transaction totals")
    payload: dict[str, Any] = {
        "event_type": BillingEventType.payment_succeeded if succeeded else BillingEventType.payment_failed,
        "payment": BillingPaymentInfo(
            provider_payment_id=transaction_id,
            amount_minor=total - tax,
            tax_minor=tax,
            currency=currency,
            purpose="subscription" if subscription_id or recurring else "credit_topup",
            status="succeeded" if succeeded else "failed",
            refs=refs,
        ),
    }
    if subscription_id:
        cycle = regular and total > 0
        start, end = _period(data.get("billing_period")) if cycle else (None, None)
        payload["subscription"] = BillingSubscriptionInfo(
            provider_subscription_id=subscription_id,
            cycle_payment=cycle,
            refs=refs,
            period_start=start,
            period_end=end,
        )
    return payload


def _adjustment(event_type: str, data: dict[str, Any]) -> dict[str, Any] | None:
    action = require_provider_string(data.get("action"), "Paddle adjustment.action")
    if action != "refund" and action not in _CHARGEBACKS:
        return None
    payment_id = require_provider_string(data.get("transaction_id"), "Paddle adjustment.transaction_id")
    reason = optional_provider_string(data.get("reason"), "Paddle adjustment.reason")
    status = require_provider_string(data.get("status"), "Paddle adjustment.status")
    if action == "refund":
        states: dict[str, Literal["pending", "succeeded", "failed"]] = {
            "pending_approval": "pending",
            "approved": "succeeded",
            "rejected": "failed",
        }
        if status not in states:
            raise ValueError("Unsupported Paddle refund status")
        totals = _object(data.get("totals"), "adjustment.totals")
        return {
            "event_type": BillingEventType.refund_failed
            if status == "rejected"
            else BillingEventType(event_type.replace("adjustment.", "refund.")),
            "refund": BillingRefundInfo(
                provider_refund_id=require_provider_string(data.get("id"), "Paddle adjustment.id"),
                provider_payment_id=payment_id,
                amount_minor=require_minor_units(totals.get("total"), "Paddle adjustment.totals.total", positive=True),
                currency=require_currency(data.get("currency_code"), "Paddle adjustment.currency_code"),
                status=states[status],
                reason=reason,
            ),
        }
    reversed_charge = status == "reversed" or action in {"chargeback_reverse", "chargeback_warning_reverse"}
    warning = action == "chargeback_warning" and not reversed_charge
    return {
        "event_type": BillingEventType.dispute_created if warning else BillingEventType.dispute_closed,
        "dispute": BillingDisputeInfo(
            # A reversal has its own adjustment ID. The transaction links both sides.
            provider_dispute_id=payment_id,
            provider_payment_id=payment_id,
            status="won" if reversed_charge else "needs_response" if warning else "lost",
            reason=reason,
        ),
    }


def _checkout_identity(data: dict[str, Any], transaction_key: str) -> tuple[str, dict[str, str]]:
    custom = _object(data.get("custom_data"), "custom_data")
    metadata = {key: value for key, value in custom.items() if isinstance(value, str)}
    metadata.pop("auto_recharge_attempt_id", None)
    metadata.pop("__proto__", None)
    metadata["paddle_transaction_id"] = require_provider_string(data.get(transaction_key), "Paddle transaction ID")
    for key in ("checkout_intent_id", "bursar_account_id"):
        metadata[key] = require_provider_string(metadata.get(key), f"Paddle {key}")
    return metadata["bursar_account_id"], metadata


async def handle_paddle_billing_event(
    *,
    event_type: str,
    event_id: str,
    occurred_at: str,
    data: dict[str, Any],
    sink: BillingEventSink,
) -> None:
    """Submit a verified notification. Only the originating checkout can supply identity."""
    payload: dict[str, Any] | None
    transaction_key = None
    if event_type in _SUBSCRIPTIONS:
        payload = {"event_type": _SUBSCRIPTIONS[event_type], "subscription": _subscription(data)}
        if event_type == "subscription.created":
            transaction_key = "transaction_id"
    elif event_type in _TRANSACTIONS:
        payload = _transaction(event_type, data)
        if data.get("origin") == "api":
            transaction_key = "id"
    elif event_type in {"adjustment.created", "adjustment.updated"}:
        payload = _adjustment(event_type, data)
    else:
        return
    if payload is None:
        return
    if transaction_key:
        payload["account_id"], payload["metadata"] = _checkout_identity(data, transaction_key)
    customer_id = optional_provider_string(data.get("customer_id"), "Paddle customer_id")
    event = BillingEvent(
        provider="paddle",
        event_id=event_id,
        occurred_at=occurred_at,
        customer=BillingCustomerInfo(provider_customer_id=customer_id) if customer_id else None,
        **payload,
    )
    call_billing_event_sink(sink, event)

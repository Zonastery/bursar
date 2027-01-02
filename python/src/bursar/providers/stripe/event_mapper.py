from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from bursar.billing.contracts import BillingEventSink
from bursar.billing.types import (
    BillingCustomerInfo,
    BillingDisputeInfo,
    BillingEvent,
    BillingEventType,
    BillingInvoiceInfo,
    BillingPaymentInfo,
    BillingRefundInfo,
    BillingSubscriptionInfo,
    BillingSubscriptionStatus,
    ProviderRef,
)
from bursar.providers._shared import (
    call_billing_event_sink,
    parse_subscription_status,
    require_currency,
    require_minor_units,
    require_provider_string,
)
from bursar.providers.types import ProviderLogger, StdlibProviderLogger
from bursar.shared.diagnostics import persisted_diagnostic_summary

if TYPE_CHECKING:
    from stripe import StripeClient

_log = StdlibProviderLogger(logging.getLogger(__name__))

_SUBSCRIPTION_EVENTS = {
    "customer.subscription.created": BillingEventType.subscription_created,
    "customer.subscription.paused": BillingEventType.subscription_paused,
    "customer.subscription.resumed": BillingEventType.subscription_resumed,
    "customer.subscription.trial_will_end": BillingEventType.subscription_trial_will_end,
    "customer.subscription.updated": BillingEventType.subscription_updated,
    "customer.subscription.deleted": BillingEventType.subscription_canceled,
}


class _EventFields(TypedDict):
    provider: str
    event_id: str
    occurred_at: str
    account_id: str | None
    metadata: dict[str, str]


def _value(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    getter = getattr(obj, "get", None)
    if callable(getter):
        return getter(key, default)
    return getattr(obj, key, default)


def _timestamp(value: int | float | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value, tz=UTC).isoformat()


def _expandable_id(raw: Any) -> str | None:
    if isinstance(raw, str):
        return raw if raw else None
    identifier = _value(raw, "id")
    return identifier if isinstance(identifier, str) and identifier else None


def _metadata(raw: Any) -> dict[str, str]:
    if not raw:
        return {}
    items = raw.items() if hasattr(raw, "items") else []
    return {str(key): str(value) for key, value in items}


def _price_refs(price: Any) -> ProviderRef | None:
    price_id = _expandable_id(price)
    product_id = _expandable_id(_value(price, "product"))
    if not price_id and not product_id:
        return None
    return ProviderRef(price_id=price_id, product_id=product_id)


def _subscription_info(sub: Any) -> BillingSubscriptionInfo:
    items = _value(_value(sub, "items"), "data")
    item = items[0] if items else None
    status = parse_subscription_status(_value(sub, "status"))
    if status is None:
        raise ValueError("Stripe returned an unsupported subscription status")
    return BillingSubscriptionInfo(
        provider_subscription_id=require_provider_string(_value(sub, "id"), "Stripe subscription.id"),
        status=status,
        cancel_at_period_end=_value(sub, "cancel_at_period_end"),
        period_start=_timestamp(_value(item, "current_period_start")),
        period_end=_timestamp(_value(item, "current_period_end")),
        trial_end=_timestamp(_value(sub, "trial_end")),
        cancel_at=_timestamp(_value(sub, "cancel_at")),
        ended_at=_timestamp(_value(sub, "ended_at")),
        refs=_price_refs(_value(item, "price")),
    )


def _customer_ref(data: Any) -> BillingCustomerInfo | None:
    customer_id = _expandable_id(_value(data, "customer"))
    return BillingCustomerInfo(provider_customer_id=customer_id) if customer_id else None


def _customer_info(session: Any) -> BillingCustomerInfo | None:
    raw_customer = _value(session, "customer")
    customer_id = _expandable_id(raw_customer)
    customer_email = None if isinstance(raw_customer, str) else _value(raw_customer, "email")
    customer_details = _value(session, "customer_details", {}) or {}
    email = customer_email or _value(customer_details, "email")
    if not customer_id and not email:
        return None
    return BillingCustomerInfo(
        provider_customer_id=customer_id,
        email=str(email) if email else None,
    )


def _checkout_payment_info(
    session: Any,
    expanded: Any,
    status: Literal["succeeded", "failed"],
) -> BillingPaymentInfo:
    line_items = _value(expanded, "line_items", {}) or {}
    line_data = _value(line_items, "data", []) or []
    if _value(line_items, "has_more") or len(line_data) > 1:
        raise ValueError("Stripe checkout must contain at most one line item")
    price = _value(line_data[0], "price", {}) if line_data else {}
    total_details = _value(session, "total_details", {}) or {}
    shipping = _value(total_details, "amount_shipping")
    if (
        shipping is not None
        and require_minor_units(shipping, "Stripe checkout session.total_details.amount_shipping") != 0
    ):
        raise ValueError("Stripe checkout shipping charges are not supported")
    discount = _value(total_details, "amount_discount")
    line_discount = _value(line_data[0], "amount_discount") if line_data else None
    if (
        status == "succeeded"
        and _value(session, "mode") == "payment"
        and (
            (
                discount is not None
                and require_minor_units(discount, "Stripe checkout session.total_details.amount_discount") != 0
            )
            or (
                line_discount is not None
                and require_minor_units(line_discount, "Stripe checkout line item.amount_discount") != 0
            )
        )
    ):
        raise ValueError("Stripe checkout discounts are not supported for top-ups")
    price_id = _value(price, "id")
    if (
        status == "succeeded"
        and _value(session, "mode") == "payment"
        and (not isinstance(price_id, str) or not price_id.strip())
    ):
        raise ValueError("Stripe successful top-up requires one expanded line item with a price ID")
    tax_minor = require_minor_units(
        _value(total_details, "amount_tax") if _value(total_details, "amount_tax") is not None else 0,
        "Stripe checkout session.total_details.amount_tax",
    )
    total_minor = require_minor_units(_value(session, "amount_total"), "Stripe checkout session.amount_total")
    if tax_minor > total_minor:
        raise ValueError("Stripe checkout tax must not exceed amount_total")
    payment_intent_id = _expandable_id(_value(session, "payment_intent"))
    provider_payment_id = payment_intent_id or _value(session, "id")
    return BillingPaymentInfo(
        provider_payment_id=require_provider_string(
            provider_payment_id,
            "Stripe checkout session payment identifier",
        ),
        amount_minor=total_minor - tax_minor,
        tax_minor=tax_minor,
        currency=require_currency(_value(session, "currency"), "Stripe checkout session.currency"),
        purpose="subscription" if _value(session, "mode") == "subscription" else "credit_topup",
        status=status,
        refs=_price_refs(price),
    )


def _invoice_payment_id(invoice: Any) -> str | None:
    payments = _value(invoice, "payments")
    data = _value(payments, "data", []) or []
    if not payments or _value(payments, "has_more") or len(data) != 1:
        return None
    return _expandable_id(_value(_value(data[0], "payment"), "payment_intent"))


def _invoice_tax_minor(invoice: Any) -> int:
    taxes = _value(invoice, "total_taxes", []) or []
    return require_minor_units(
        sum(require_minor_units(_value(tax, "amount"), "Stripe invoice.total_taxes.amount") for tax in taxes),
        "Stripe invoice.total_taxes",
    )


def _stripe_dispute_status(value: object) -> Literal["needs_response", "under_review", "won", "lost", "closed"]:
    status = require_provider_string(value, "Stripe dispute.status")
    statuses: dict[str, Literal["needs_response", "under_review", "won", "lost", "closed"]] = {
        "needs_response": "needs_response",
        "warning_needs_response": "needs_response",
        "under_review": "under_review",
        "warning_under_review": "under_review",
        "won": "won",
        "prevented": "won",
        "lost": "lost",
        "warning_closed": "closed",
    }
    normalized = statuses.get(status)
    if normalized is None:
        raise ValueError(f"Unsupported Stripe dispute status: {status}")
    return normalized


async def _checkout_event(
    event_type: str,
    session: Any,
    base: _EventFields,
    stripe: StripeClient,
    logger: ProviderLogger,
) -> BillingEvent | None:
    mode = _value(session, "mode")
    if mode == "setup":
        return None
    if event_type == "checkout.session.completed" and _value(session, "payment_status") == "unpaid":
        logger.debug("Stripe Checkout completed with a delayed payment", {"sessionId": _value(session, "id")})
        return None

    base["metadata"] = {**base["metadata"], **_metadata(_value(session, "metadata"))}
    base["account_id"] = (
        base["account_id"] or _value(session, "client_reference_id") or base["metadata"].get("bursar_account_id")
    )
    customer = _customer_info(session)
    if event_type == "checkout.session.expired":
        return BillingEvent(**base, event_type=BillingEventType.checkout_expired, customer=customer)

    failed = event_type == "checkout.session.async_payment_failed"
    if mode not in ("payment", "subscription"):
        raise ValueError("Stripe checkout mode must be payment or subscription")
    subscription_id = (_expandable_id(_value(session, "subscription")) or "").strip() or None
    if not failed and mode == "subscription" and not subscription_id:
        raise ValueError("Stripe successful subscription checkout requires a subscription ID")
    payment_status = _value(session, "payment_status")
    if (
        not failed
        and payment_status != "paid"
        and not (mode == "subscription" and payment_status == "no_payment_required")
    ):
        raise ValueError("Stripe successful checkout has an inconsistent payment status")

    subscription = None
    if subscription_id and (failed or mode == "subscription"):
        subscription = _subscription_info(await stripe.v1.subscriptions.retrieve_async(subscription_id))
        if not failed:
            return BillingEvent(
                **base, event_type=BillingEventType.checkout_completed, customer=customer, subscription=subscription
            )
    expanded = await stripe.v1.checkout.sessions.retrieve_async(_value(session, "id"), {"expand": ["line_items"]})
    payment = _checkout_payment_info(session, expanded, "failed" if failed else "succeeded")
    if failed:
        return BillingEvent(
            **base,
            event_type=BillingEventType.payment_failed,
            customer=customer,
            subscription=subscription,
            payment=payment,
        )
    return BillingEvent(**base, event_type=BillingEventType.payment_succeeded, customer=customer, payment=payment)


def _subscription_event(event_type: str, data: Any, base: _EventFields) -> BillingEvent:
    kind = _SUBSCRIPTION_EVENTS[event_type]
    subscription = _subscription_info(data)
    if event_type == "customer.subscription.updated":
        if _value(data, "status") == "canceled":
            kind = BillingEventType.subscription_canceled
        elif _value(data, "cancel_at_period_end"):
            kind = BillingEventType.subscription_cancellation_scheduled
    elif event_type == "customer.subscription.deleted":
        subscription.status = BillingSubscriptionStatus.canceled
        subscription.ended_at = subscription.ended_at or base["occurred_at"]
    return BillingEvent(**base, event_type=kind, customer=_customer_ref(data), subscription=subscription)


async def _invoice_event(
    event_type: str,
    data: Any,
    base: _EventFields,
    stripe: StripeClient,
    logger: ProviderLogger,
) -> BillingEvent | None:
    details = _value(_value(data, "parent"), "subscription_details")
    subscription_id = _expandable_id(_value(details, "subscription")) or _expandable_id(_value(data, "subscription"))
    if not subscription_id:
        logger.debug(f"{event_type}: no subscription reference", {"invoiceId": _value(data, "id")})
        return None

    sub = await stripe.v1.subscriptions.retrieve_async(subscription_id)
    subscription_metadata = _metadata(_value(sub, "metadata"))
    base["metadata"] = {
        **subscription_metadata,
        **base["metadata"],
        **_metadata(_value(details, "metadata")),
        **_metadata(_value(data, "metadata")),
    }
    base["account_id"] = (
        base["account_id"]
        or base["metadata"].get("bursar_account_id")
        or subscription_metadata.get("bursar_account_id")
    )
    subscription = _subscription_info(sub)
    missing = object()
    reason = _value(data, "billing_reason", missing)
    subscription.cycle_payment = None if reason is missing else reason in ("subscription_create", "subscription_cycle")
    paid = event_type == "invoice.paid"
    invoice = BillingInvoiceInfo(
        provider_invoice_id=require_provider_string(_value(data, "id"), "Stripe invoice.id"),
        status="paid" if paid else "open",
        amount_paid_minor=require_minor_units(_value(data, "amount_paid"), "Stripe invoice.amount_paid"),
        amount_due_minor=require_minor_units(_value(data, "amount_due"), "Stripe invoice.amount_due"),
        currency=require_currency(_value(data, "currency"), "Stripe invoice.currency"),
    )
    if paid:
        invoice.period_start = subscription.period_start = subscription.period_start or _timestamp(
            _value(data, "period_start")
        )
        invoice.period_end = subscription.period_end = subscription.period_end or _timestamp(_value(data, "period_end"))
        return BillingEvent(
            **base,
            event_type=BillingEventType.invoice_paid,
            customer=_customer_ref(data),
            subscription=subscription,
            invoice=invoice,
        )
    payment = None
    if payment_id := _invoice_payment_id(data):
        kind = BillingEventType.payment_failed
        payment = BillingPaymentInfo(
            provider_payment_id=payment_id,
            amount_minor=require_minor_units(_value(data, "subtotal"), "Stripe invoice.subtotal"),
            tax_minor=_invoice_tax_minor(data),
            currency=invoice.currency,
            purpose="subscription",
            status="failed",
            refs=subscription.refs,
        )
    else:
        kind = BillingEventType.invoice_payment_failed
    return BillingEvent(
        **base,
        event_type=kind,
        customer=_customer_ref(data),
        subscription=subscription,
        invoice=invoice,
        payment=payment,
    )


def _payment_intent_event(event_type: str, data: Any, base: _EventFields) -> BillingEvent | None:
    metadata = base["metadata"]
    if not metadata.get("auto_recharge_attempt_id"):
        return None
    succeeded = event_type == "payment_intent.succeeded"
    canceled = event_type == "payment_intent.canceled"
    return BillingEvent(
        **base,
        event_type=BillingEventType.payment_succeeded if succeeded else BillingEventType.payment_failed,
        payment=BillingPaymentInfo(
            provider_payment_id=require_provider_string(_value(data, "id"), "Stripe payment intent.id"),
            amount_minor=require_minor_units(_value(data, "amount"), "Stripe payment intent.amount"),
            tax_minor=0,
            currency=require_currency(_value(data, "currency"), "Stripe payment intent.currency"),
            purpose="credit_topup",
            status="succeeded" if succeeded else "canceled" if canceled else "failed",
            refs=ProviderRef(product_id=metadata.get("product_id"), price_id=metadata.get("price_id")),
        ),
    )


def _dispute_event(event_type: str, data: Any, base: _EventFields) -> BillingEvent:
    payment_id = _expandable_id(_value(data, "payment_intent")) or _expandable_id(_value(data, "charge"))
    closed = event_type == "charge.dispute.closed"
    return BillingEvent(
        **base,
        event_type=BillingEventType.dispute_closed if closed else BillingEventType.dispute_created,
        dispute=BillingDisputeInfo(
            provider_dispute_id=require_provider_string(_value(data, "id"), "Stripe dispute.id"),
            provider_payment_id=require_provider_string(payment_id, "Stripe dispute payment identifier"),
            status=_stripe_dispute_status(_value(data, "status")),
            reason=_value(data, "reason"),
        ),
    )


def _refund_event(event_type: str, data: Any, base: _EventFields) -> BillingEvent:
    status = "failed" if event_type == "refund.failed" else _value(data, "status")
    return BillingEvent(
        **base,
        event_type=BillingEventType(event_type),
        refund=BillingRefundInfo(
            provider_refund_id=require_provider_string(_value(data, "id"), "Stripe refund.id"),
            provider_payment_id=require_provider_string(
                _expandable_id(_value(data, "payment_intent")), "Stripe refund.payment_intent"
            ),
            amount_minor=require_minor_units(_value(data, "amount"), "Stripe refund.amount", positive=True),
            currency=require_currency(_value(data, "currency"), "Stripe refund.currency"),
            reason=_value(data, "reason"),
            status=status if status in ("succeeded", "failed", "canceled") else "pending",
        ),
    )


async def handle_stripe_billing_event(
    event_type: str,
    event_id: str,
    data: Any,
    account_id: str | None,
    metadata: dict[str, str],
    sink: BillingEventSink,
    stripe: StripeClient,
    logger: ProviderLogger | None = None,
    event_created: int | float | None = None,
) -> None:
    occurred_at = _timestamp(event_created)
    if occurred_at is None:
        raise ValueError("Stripe event.created is required")
    if logger is None:
        logger = _log

    base: _EventFields = {
        "provider": "stripe",
        "event_id": event_id,
        "occurred_at": occurred_at,
        "account_id": account_id,
        "metadata": metadata,
    }
    try:
        if event_type in (
            "checkout.session.completed",
            "checkout.session.async_payment_succeeded",
            "checkout.session.async_payment_failed",
            "checkout.session.expired",
        ):
            event = await _checkout_event(event_type, data, base, stripe, logger)
        elif event_type in ("invoice.paid", "invoice.payment_failed"):
            event = await _invoice_event(event_type, data, base, stripe, logger)
        else:
            if event_type in _SUBSCRIPTION_EVENTS:
                handler = _subscription_event
            elif event_type in ("payment_intent.succeeded", "payment_intent.payment_failed", "payment_intent.canceled"):
                handler = _payment_intent_event
            elif event_type in ("charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed"):
                handler = _dispute_event
            elif event_type in ("refund.created", "refund.updated", "refund.failed"):
                handler = _refund_event
            else:
                logger.debug("Unhandled Stripe webhook event", {"eventType": event_type})
                return
            base["metadata"] = {**metadata, **_metadata(_value(data, "metadata"))}
            base["account_id"] = account_id or base["metadata"].get("bursar_account_id")
            event = handler(event_type, data, base)
        if event is not None:
            call_billing_event_sink(sink, event)
    except Exception as exc:
        logger.error(
            "Stripe webhook processing failed",
            {"eventType": event_type, "err": persisted_diagnostic_summary(exc, "webhook_processing_failed")},
        )
        raise

"""Realistic Dodo webhook payloads.

These match what Dodo actually sends — no ``data.id``/``data.payment_id`` on
subscription events, and dates in JS ``Date.prototype.toString()`` format.
"""

from typing import Any

from bursar.billing.contracts import BillingEventSink
from bursar.providers.dodo.event_mapper import handle_dodo_billing_event

DODO_JS_DATE = "Sat Jul 18 2026 05:15:24 GMT+0000 (Coordinated Universal Time)"
DODO_ISO_DATE = "2026-07-18T05:15:24+00:00"


def dodo_event_id(event_type: str, object_id: str) -> str:
    return f"wh-{event_type}-{object_id}"


async def map_dodo_event(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    sink: BillingEventSink,
    *,
    event_id: str | None = None,
) -> None:
    await handle_dodo_billing_event(
        event_id=event_id
        or dodo_event_id(
            event_type,
            str(data.get(event_type.split(".")[0] + "_id") or data.get("id") or "missing"),
        ),
        event_type=event_type,
        data=data,
        event_timestamp=DODO_ISO_DATE,
        account_id=account_id,
        metadata=metadata,
        sink=sink,
    )


DODO_SUBSCRIPTION_ACTIVE = {
    "subscription_id": "sub_dodo_active_001",
    "status": "active",
    "product_id": "prod_monk",
    "payment_frequency_interval": "Month",
    "payment_frequency_count": 1,
    "previous_billing_date": DODO_JS_DATE,
    "next_billing_date": "Sat Aug 18 2026 05:15:24 GMT+0000 (Coordinated Universal Time)",
}

DODO_SUBSCRIPTION_ACTIVE_PLAN_SLUG = {
    "subscription_id": "sub_dodo_slug_001",
    "status": "active",
    "payment_frequency_interval": "Month",
    "payment_frequency_count": 1,
    "previous_billing_date": DODO_JS_DATE,
    "next_billing_date": DODO_JS_DATE,
}

DODO_SUBSCRIPTION_ACTIVE_NO_DATES = {
    "subscription_id": "sub_dodo_no_dates",
    "status": "active",
    "product_id": "prod_monk",
}

DODO_SUBSCRIPTION_RENEWED = {
    "subscription_id": "sub_dodo_renewed_001",
    "status": "active",
    "product_id": "prod_monk",
    "payment_frequency_interval": "Month",
    "payment_frequency_count": 1,
    "previous_billing_date": DODO_JS_DATE,
    "next_billing_date": DODO_JS_DATE,
}

DODO_SUBSCRIPTION_UPDATED = {
    "subscription_id": "sub_dodo_updated_001",
    "status": "active",
    "product_id": "prod_monk",
    "next_billing_date": DODO_JS_DATE,
}

DODO_SUBSCRIPTION_CANCELLED = {
    "subscription_id": "sub_dodo_cancelled_001",
    "product_id": "prod_monk",
}

DODO_SUBSCRIPTION_EXPIRED = {
    "subscription_id": "sub_dodo_expired_001",
}

DODO_SUBSCRIPTION_FAILED = {
    "subscription_id": "sub_dodo_failed_001",
}

DODO_SUBSCRIPTION_ON_HOLD = {
    "subscription_id": "sub_dodo_on_hold_001",
}

DODO_SUBSCRIPTION_PLAN_CHANGED = {
    "subscription_id": "sub_dodo_plan_change_001",
    "product_id": "prod_sage",
    "cancel_at_next_billing_date": True,
}

DODO_PAYMENT_SUCCEEDED = {
    "id": "pay_dodo_success_001",
    "payment_id": "pay_dodo_success_001",
    "subscription_id": "sub_dodo_active_001",
    "settlement_amount": 2999,
    "settlement_currency": "USD",
    "settlement_tax": 240,
    "total_amount": 2999,
    "currency": "USD",
    "tax": 240,
    "product_id": "prod_monk",
}

DODO_PAYMENT_FAILED = {
    "id": "pay_dodo_failed_001",
    "payment_id": "pay_dodo_failed_001",
    "subscription_id": "sub_dodo_active_001",
    "total_amount": 2999,
    "currency": "USD",
    "tax": 240,
}

DODO_REFUND_SUCCEEDED = {
    "id": "refund_dodo_001",
    "payment_id": "pay_dodo_success_001",
    "refund_amount": 2999,
    "currency": "USD",
    "reason": "Customer requested",
}

DODO_DISPUTE_OPENED = {
    "id": "dispute_dodo_001",
    "payment_id": "pay_dodo_success_001",
    "reason": "fraudulent",
}

DODO_DISPUTE_WON_CLOSED = {
    "id": "dispute_dodo_won_001",
    "payment_id": "pay_dodo_success_001",
}

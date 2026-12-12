from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypedDict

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
    optional_provider_boolean,
    optional_provider_string,
    require_currency,
    require_minor_units,
    require_provider_string,
)
from bursar.providers.types import ProviderLogger, StdlibProviderLogger

_log = StdlibProviderLogger(logging.getLogger(__name__))

_SUBSCRIPTION_EVENTS: dict[str, tuple[BillingEventType, BillingSubscriptionStatus | None]] = {
    "subscription.active": (BillingEventType.subscription_created, BillingSubscriptionStatus.active),
    "subscription.renewed": (BillingEventType.subscription_renewed, BillingSubscriptionStatus.active),
    "subscription.cancelled": (BillingEventType.subscription_canceled, BillingSubscriptionStatus.canceled),
    "subscription.expired": (BillingEventType.subscription_expired, BillingSubscriptionStatus.expired),
    "subscription.failed": (BillingEventType.subscription_updated, BillingSubscriptionStatus.past_due),
    "subscription.on_hold": (BillingEventType.subscription_updated, BillingSubscriptionStatus.past_due),
    "subscription.paused": (BillingEventType.subscription_paused, BillingSubscriptionStatus.paused),
    "subscription.updated": (BillingEventType.subscription_updated, None),
    "subscription.plan_changed": (BillingEventType.subscription_plan_changed, BillingSubscriptionStatus.active),
}

_DISPUTE_EVENTS: dict[
    str, tuple[BillingEventType, Literal["needs_response", "under_review", "won", "lost", "closed"]]
] = {
    "dispute.opened": (BillingEventType.dispute_created, "needs_response"),
    "dispute.challenged": (BillingEventType.dispute_created, "under_review"),
    "dispute.won": (BillingEventType.dispute_closed, "won"),
    "dispute.lost": (BillingEventType.dispute_closed, "lost"),
    "dispute.accepted": (BillingEventType.dispute_closed, "lost"),
    "dispute.cancelled": (BillingEventType.dispute_closed, "closed"),
    "dispute.expired": (BillingEventType.dispute_closed, "closed"),
}

_DODO_SUBSCRIPTION_STATUS: dict[str, BillingSubscriptionStatus] = {
    "pending": BillingSubscriptionStatus.incomplete,
    "trialing": BillingSubscriptionStatus.trialing,
    "active": BillingSubscriptionStatus.active,
    "paused": BillingSubscriptionStatus.paused,
    "on_hold": BillingSubscriptionStatus.past_due,
    "cancelled": BillingSubscriptionStatus.canceled,
    "failed": BillingSubscriptionStatus.past_due,
    "expired": BillingSubscriptionStatus.expired,
}

_DODO_EXACT_TIMESTAMP = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)(Z|[+-]\d{2}:?\d{2})$",
    re.IGNORECASE,
)


def _exact_submicro_timestamp(raw: object) -> tuple[str, str] | None:
    if not isinstance(raw, str):
        return None
    match = _DODO_EXACT_TIMESTAMP.fullmatch(raw.strip())
    if not match:
        return None
    fraction = match.group(2)
    if len(fraction) <= 6 or not fraction[6:].strip("0"):
        return None
    try:
        base = datetime.fromisoformat(match.group(1) + match.group(3)).astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    exact = f"{base.strftime('%Y-%m-%dT%H:%M:%S')}.{fraction.rstrip('0')}Z"
    micros = int(fraction[:6])
    tail = fraction[6:]
    if tail[0] > "5" or (tail[0] == "5" and (tail[1:].strip("0") or micros % 2)):
        micros += 1
    rounded = (base + timedelta(microseconds=micros)).isoformat()
    return exact, rounded


def _normalize_interval(value: object, field: str) -> Literal["day", "week", "month", "year"] | None:
    if value is None:
        return None
    interval = require_provider_string(value, field).lower()
    if interval not in ("day", "week", "month", "year"):
        raise ValueError(f"{field} must be day, week, month, or year")
    return interval


def _normalize_date(raw: Any) -> str | None:
    if not raw:
        return None
    exact = _exact_submicro_timestamp(raw)
    if exact:
        return exact[1]
    s = str(raw)
    try:
        parsed = datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(UTC).isoformat()
    except (ValueError, TypeError):
        pass
    try:
        import email.utils
        import re

        cleaned = re.sub(r"\s*\([^)]*\)", "", s)
        fixed = re.sub(r"\s*GMT([+-]\d{4})\s*", r" \1 ", cleaned)
        fixed = re.sub(r"\s*GMT\s*", " +0000 ", fixed).strip()
        parsed = email.utils.parsedate_to_datetime(fixed)
        if parsed and parsed.tzinfo:
            return parsed.astimezone(UTC).isoformat()
        if parsed:
            return None
    except (ValueError, TypeError, IndexError, OverflowError):
        return None
    return None


def _optional_date(raw: object, field: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str | datetime):
        raise ValueError(f"{field} must be a valid instant")
    normalized = _normalize_date(raw)
    if normalized is None:
        raise ValueError(f"{field} must be a valid instant")
    return normalized


def _optional_object(value: object, field: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _product_id(data: dict[str, Any]) -> str | None:
    direct = optional_provider_string(data.get("product_id"), "Dodo product_id")
    product_cart = data.get("product_cart")
    if product_cart is None:
        return direct
    if not isinstance(product_cart, list):
        raise ValueError("Dodo product_cart must be an array")
    product = direct
    for item in product_cart:
        if not isinstance(item, dict):
            raise ValueError("Dodo product_cart item must be an object")
        product_id = optional_provider_string(
            item.get("product_id"),
            "Dodo product_cart item.product_id",
        )
        if product and product_id and product != product_id:
            raise ValueError("Dodo payment must identify at most one product")
        product = product or product_id
    return product


def _payment_subscription_id(data: dict[str, Any]) -> str | None:
    subscription_id = optional_provider_string(data.get("subscription_id"), "Dodo payment.subscription_id")
    if data.get("is_multi_subscription") is True:
        raise ValueError("Dodo payment must identify at most one subscription")
    if "subscription_ids" in data:
        values = data["subscription_ids"]
        if not isinstance(values, list) or len(values) > 1:
            raise ValueError("Dodo payment must identify at most one subscription")
        if values:
            listed = optional_provider_string(values[0], "Dodo payment.subscription_ids")
            if subscription_id and listed != subscription_id:
                raise ValueError("Dodo payment subscription IDs conflict")
            subscription_id = subscription_id or listed
    periods = data.get("service_periods")
    if periods is not None and not isinstance(periods, list):
        raise ValueError("Dodo payment.service_periods must be an array")
    if not subscription_id and (
        data.get("is_update_payment_method") is True or data.get("charge_type") is not None or periods
    ):
        raise ValueError("Dodo subscription payment must identify a subscription")
    return subscription_id


def _payment_cycle(data: dict[str, Any], subscription_id: str, *, succeeded: bool) -> bool | None:
    if not any(key in data for key in ("charge_type", "is_update_payment_method", "service_periods")):
        return None
    periods = data.get("service_periods")
    return (
        data.get("is_update_payment_method") is not True
        and data.get("charge_type") in ("new", "renewal")
        and (
            not succeeded
            or "service_periods" not in data
            or (
                isinstance(periods, list)
                and any(
                    isinstance(period, dict) and period.get("subscription_id") == subscription_id for period in periods
                )
            )
        )
    )


def _payment_amounts(data: dict[str, Any]) -> tuple[int, int, str]:
    total = require_minor_units(data.get("total_amount"), "Dodo payment.total_amount")
    tax = require_minor_units(data.get("tax") if data.get("tax") is not None else 0, "Dodo payment.tax")
    if tax > total:
        raise ValueError("Dodo payment.tax must not exceed total_amount")
    return total - tax, tax, require_currency(data.get("currency"), "Dodo payment.currency")


def _subscription_refs(data: dict[str, Any], metadata: dict[str, str]) -> ProviderRef | None:
    product_id = _product_id(data)
    if product_id:
        return ProviderRef(product_id=product_id)
    if "checkout_intent_id" in metadata:
        return None
    lookup_key = metadata.get("plan_slug", "").strip()
    return ProviderRef(lookup_key=lookup_key) if lookup_key else None


def _subscription_fields(data: dict[str, Any], metadata: dict[str, str]) -> dict[str, Any]:
    interval = (
        _normalize_interval(
            data.get("payment_frequency_interval"),
            "Dodo subscription.payment_frequency_interval",
        )
        or _normalize_interval(
            data.get("subscription_period_interval"),
            "Dodo subscription.subscription_period_interval",
        )
        or _normalize_interval(metadata.get("billing_interval"), "Dodo metadata.billing_interval")
    )
    raw_interval_count = data.get("payment_frequency_count")
    if raw_interval_count is None:
        raw_interval_count = data.get("subscription_period_count")
    if raw_interval_count is None and interval:
        raw_interval_count = 1
    if raw_interval_count is not None and interval is None:
        raise ValueError("Dodo subscription interval count requires an interval")
    result: dict[str, Any] = {}
    if interval:
        result["interval"] = interval
    if raw_interval_count is not None:
        result["interval_count"] = require_minor_units(
            raw_interval_count,
            "Dodo subscription interval count",
            positive=True,
        )
    period_start = _optional_date(
        data.get("previous_billing_date"),
        "Dodo subscription.previous_billing_date",
    )
    if period_start:
        result["period_start"] = period_start
    cancel_at_period_end = optional_provider_boolean(
        data.get("cancel_at_next_billing_date"),
        "Dodo subscription.cancel_at_next_billing_date",
    )
    if cancel_at_period_end is not None:
        result["cancel_at_period_end"] = cancel_at_period_end
    return result


def _make_customer_info(data: dict[str, Any]) -> BillingCustomerInfo | None:
    nested_customer = _optional_object(data.get("customer"), "Dodo customer") or {}
    customer_id = optional_provider_string(data.get("customer_id"), "Dodo customer_id") or optional_provider_string(
        nested_customer.get("customer_id"),
        "Dodo customer.customer_id",
    )
    if customer_id is None:
        return None
    return BillingCustomerInfo(
        provider_customer_id=customer_id,
        email=optional_provider_string(nested_customer.get("email"), "Dodo customer.email"),
    )


def _subscription_status(value: object, logger: ProviderLogger) -> BillingSubscriptionStatus | None:
    if value is None:
        return None
    raw = require_provider_string(value, "Dodo subscription.status")
    status = _DODO_SUBSCRIPTION_STATUS.get(raw)
    if status is None:
        logger.warning("Unsupported Dodo subscription status", {"status": raw})
    return status


def dodo_billing_event_id(
    event_type: str,
    data: dict[str, Any],
    event_timestamp: object,
) -> str:
    resource_key = (
        "payment_id"
        if event_type.startswith("payment.")
        else "subscription_id"
        if event_type.startswith("subscription.")
        else "refund_id"
        if event_type.startswith("refund.")
        else "dispute_id"
        if event_type.startswith("dispute.")
        else "id"
    )
    source_id = data.get(resource_key)
    if source_id is None:
        source_id = data.get("id")
    object_id = require_provider_string(source_id, "Dodo webhook object identifier")
    exact = _exact_submicro_timestamp(event_timestamp)
    occurred_at = exact[0] if exact else _normalize_date(event_timestamp)
    if occurred_at is None:
        raise ValueError("Dodo webhook timestamp must be a valid instant")
    event_id = f"dodo:{event_type}:{object_id}:{occurred_at}"
    if len(event_id.encode("utf-8")) > 255:
        raise ValueError("Dodo webhook event ID exceeds 255 bytes")
    return event_id


def _base_event(
    data: dict[str, Any],
    customer_info: BillingCustomerInfo | None,
    event_type: str,
    event_timestamp: object,
    metadata: dict[str, str] | None = None,
) -> dict:
    exact = _exact_submicro_timestamp(event_timestamp)
    occurred_at = exact[1] if exact else _normalize_date(event_timestamp)
    if occurred_at is None:
        raise ValueError("Dodo webhook timestamp must be a valid instant")
    fraction = re.search(r"[Tt ]\d{2}:\d{2}:\d{2}\.(\d+)", str(event_timestamp))
    precise_identity = isinstance(event_timestamp, str) and (fraction is None or not fraction.group(1)[6:].strip("0"))
    result: dict[str, Any] = {
        "provider": "dodo",
        "event_id": dodo_billing_event_id(event_type, data, event_timestamp),
        "occurred_at": occurred_at,
        "customer": customer_info,
        "dodo_precise_identity": precise_identity,
        "dodo_exact_identity": exact is not None,
        "dodo_trusted_identity": precise_identity,
    }
    if metadata:
        result["metadata"] = metadata
    return result


class _EventPayload(TypedDict, total=False):
    subscription: BillingSubscriptionInfo
    payment: BillingPaymentInfo
    refund: BillingRefundInfo
    dispute: BillingDisputeInfo


def _payment_subscription(
    succeeded: bool,
    data: dict[str, Any],
    subscription_id: str,
    refs: ProviderRef | None,
    logger: ProviderLogger,
) -> BillingSubscriptionInfo:
    cycle = _payment_cycle(data, subscription_id, succeeded=succeeded)
    if not succeeded:
        return BillingSubscriptionInfo(provider_subscription_id=subscription_id, cycle_payment=cycle)
    return BillingSubscriptionInfo(
        provider_subscription_id=subscription_id,
        cycle_payment=cycle,
        refs=refs,
        status=(
            BillingSubscriptionStatus.active
            if data.get("subscription_status") is None
            else _subscription_status(data.get("subscription_status"), logger)
        ),
        period_start=_optional_date(data.get("previous_billing_date"), "Dodo payment.previous_billing_date"),
        period_end=_optional_date(data.get("next_billing_date"), "Dodo payment.next_billing_date"),
    )


async def handle_dodo_billing_event(
    *,
    event_type: str,
    data: dict[str, Any],
    event_timestamp: object,
    account_id: str | None,
    metadata: dict[str, str],
    sink: BillingEventSink,
    logger: ProviderLogger | None = None,
) -> None:
    if logger is None:
        logger = _log

    payload: _EventPayload = {}
    if event_type in _SUBSCRIPTION_EVENTS:
        kind, status = _SUBSCRIPTION_EVENTS[event_type]
        sub_id = require_provider_string(data.get("subscription_id"), "Dodo subscription.subscription_id")
        if event_type in ("subscription.active", "subscription.updated") and data.get("status") is not None:
            status = _subscription_status(data["status"], logger)
        fields = _subscription_fields(data, metadata)
        if event_type in ("subscription.active", "subscription.renewed", "subscription.updated"):
            fields["period_end"] = _optional_date(data.get("next_billing_date"), "Dodo subscription.next_billing_date")
        payload["subscription"] = BillingSubscriptionInfo(
            provider_subscription_id=sub_id, status=status, refs=_subscription_refs(data, metadata), **fields
        )
    elif event_type in ("payment.succeeded", "payment.failed", "payment.cancelled"):
        succeeded = event_type == "payment.succeeded"
        kind = BillingEventType.payment_succeeded if succeeded else BillingEventType.payment_failed
        payment_id = require_provider_string(data.get("payment_id"), "Dodo payment.payment_id")
        subscription_id = _payment_subscription_id(data)
        product_id = _product_id(data)
        refs = ProviderRef(product_id=product_id) if product_id else None
        amount, tax, currency = _payment_amounts(data)
        payload["payment"] = BillingPaymentInfo(
            provider_payment_id=payment_id,
            amount_minor=amount,
            tax_minor=tax,
            currency=currency,
            purpose="subscription" if subscription_id else "credit_topup",
            status="succeeded" if succeeded else "canceled" if event_type == "payment.cancelled" else "failed",
            refs=refs,
        )
        if subscription_id:
            payload["subscription"] = _payment_subscription(succeeded, data, subscription_id, refs, logger)
    elif event_type in ("refund.succeeded", "refund.failed"):
        succeeded = event_type == "refund.succeeded"
        kind = BillingEventType.refund_created if succeeded else BillingEventType.refund_failed
        refund_id = data.get("refund_id")
        payload["refund"] = BillingRefundInfo(
            provider_refund_id=require_provider_string(
                data.get("id") if refund_id is None else refund_id, "Dodo refund.refund_id"
            ),
            provider_payment_id=require_provider_string(data.get("payment_id"), "Dodo refund.payment_id"),
            amount_minor=require_minor_units(
                data.get("refund_amount", data.get("amount")), "Dodo refund.amount", positive=True
            ),
            currency=require_currency(data.get("currency"), "Dodo refund.currency"),
            reason=optional_provider_string(data.get("reason"), "Dodo refund.reason"),
            status="succeeded" if succeeded else "failed",
        )
    elif event_type in _DISPUTE_EVENTS:
        kind, dispute_status = _DISPUTE_EVENTS[event_type]
        dispute_id = data.get("dispute_id")
        payload["dispute"] = BillingDisputeInfo(
            provider_dispute_id=require_provider_string(
                data.get("id") if dispute_id is None else dispute_id, "Dodo dispute.dispute_id"
            ),
            provider_payment_id=require_provider_string(data.get("payment_id"), "Dodo dispute.payment_id"),
            status=dispute_status,
            reason=optional_provider_string(data.get("reason"), "Dodo dispute.reason"),
        )
    else:
        logger.debug("Unhandled Dodo webhook event type", {"type": event_type})
        return

    base = _base_event(data, _make_customer_info(data), event_type, event_timestamp, metadata)
    if account_id:
        base["account_id"] = account_id
    base.update(payload)
    call_billing_event_sink(sink, BillingEvent(event_type=kind, **base))

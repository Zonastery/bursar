from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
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
    optional_provider_boolean,
    optional_provider_string,
    require_currency,
    require_minor_units,
    require_provider_string,
)
from bursar.providers.types import ProviderLogger, StdlibProviderLogger

_log = StdlibProviderLogger(logging.getLogger(__name__))

DodoEventHandler = Callable[
    [str, dict[str, Any], str | None, dict[str, str], object, BillingEventSink, ProviderLogger],
    Awaitable[None],
]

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


def _dispute_status(
    event_type: str,
) -> Literal["needs_response", "under_review", "won", "lost", "closed"]:
    match event_type:
        case "dispute.opened":
            return "needs_response"
        case "dispute.challenged":
            return "under_review"
        case "dispute.won":
            return "won"
        case "dispute.lost" | "dispute.accepted":
            return "lost"
        case _:
            return "closed"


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


def _subscription_id(data: dict[str, Any]) -> str:
    return require_provider_string(
        data.get("subscription_id"),
        "Dodo subscription.subscription_id",
    )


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


def _with_account(kw: dict, account_id: str | None) -> dict:
    if account_id:
        kw["account_id"] = account_id
    return kw


async def _handle_subscription_active(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    logger: ProviderLogger,
) -> None:
    sub_id = _subscription_id(data)
    customer_info = _make_customer_info(data)

    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.subscription_created,
        "subscription": BillingSubscriptionInfo(
            provider_subscription_id=sub_id,
            status=(
                BillingSubscriptionStatus.active
                if data.get("status") is None
                else _subscription_status(data.get("status"), logger)
            ),
            period_end=_optional_date(
                data.get("next_billing_date"),
                "Dodo subscription.next_billing_date",
            ),
            refs=_subscription_refs(data, metadata),
            **_subscription_fields(data, metadata),
        ),
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_subscription_renewed(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    sub_id = _subscription_id(data)
    customer_info = _make_customer_info(data)

    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.subscription_renewed,
        "subscription": BillingSubscriptionInfo(
            provider_subscription_id=sub_id,
            status=BillingSubscriptionStatus.active,
            period_end=_optional_date(
                data.get("next_billing_date"),
                "Dodo subscription.next_billing_date",
            ),
            **_subscription_fields(data, metadata),
            refs=_subscription_refs(data, metadata),
        ),
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_subscription_cancelled(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    sub_id = _subscription_id(data)
    customer_info = _make_customer_info(data)
    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.subscription_canceled,
        "subscription": BillingSubscriptionInfo(
            provider_subscription_id=sub_id,
            status=BillingSubscriptionStatus.canceled,
            refs=_subscription_refs(data, metadata),
            **_subscription_fields(data, metadata),
        ),
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_subscription_expired(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    sub_id = _subscription_id(data)
    customer_info = _make_customer_info(data)
    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.subscription_expired,
        "subscription": BillingSubscriptionInfo(
            provider_subscription_id=sub_id,
            status=BillingSubscriptionStatus.expired,
            refs=_subscription_refs(data, metadata),
            **_subscription_fields(data, metadata),
        ),
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_subscription_failed(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    sub_id = _subscription_id(data)
    customer_info = _make_customer_info(data)
    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.subscription_updated,
        "subscription": BillingSubscriptionInfo(
            provider_subscription_id=sub_id,
            status=BillingSubscriptionStatus.past_due,
            refs=_subscription_refs(data, metadata),
            **_subscription_fields(data, metadata),
        ),
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_subscription_on_hold(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    sub_id = _subscription_id(data)
    customer_info = _make_customer_info(data)
    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.subscription_updated,
        "subscription": BillingSubscriptionInfo(
            provider_subscription_id=sub_id,
            status=BillingSubscriptionStatus.past_due,
            refs=_subscription_refs(data, metadata),
            **_subscription_fields(data, metadata),
        ),
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_subscription_paused(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    sub_id = _subscription_id(data)
    customer_info = _make_customer_info(data)
    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.subscription_paused,
        "subscription": BillingSubscriptionInfo(
            provider_subscription_id=sub_id,
            status=BillingSubscriptionStatus.paused,
            refs=_subscription_refs(data, metadata),
            **_subscription_fields(data, metadata),
        ),
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_subscription_updated_event(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    logger: ProviderLogger,
) -> None:
    sub_id = _subscription_id(data)
    customer_info = _make_customer_info(data)
    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.subscription_updated,
        "subscription": BillingSubscriptionInfo(
            provider_subscription_id=sub_id,
            status=_subscription_status(data.get("status"), logger),
            period_end=_optional_date(
                data.get("next_billing_date"),
                "Dodo subscription.next_billing_date",
            ),
            **_subscription_fields(data, metadata),
            refs=_subscription_refs(data, metadata),
        ),
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_subscription_plan_changed(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    sub_id = _subscription_id(data)
    customer_info = _make_customer_info(data)
    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.subscription_plan_changed,
        "subscription": BillingSubscriptionInfo(
            provider_subscription_id=sub_id,
            status=BillingSubscriptionStatus.active,
            refs=_subscription_refs(data, metadata),
            **_subscription_fields(data, metadata),
        ),
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_payment_succeeded(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    logger: ProviderLogger,
) -> None:
    customer_info = _make_customer_info(data)
    payment_id = require_provider_string(data.get("payment_id"), "Dodo payment.payment_id")
    subscription_id = _payment_subscription_id(data)
    product_id = _product_id(data)
    refs = ProviderRef(product_id=product_id) if product_id else None
    amount, tax, currency = _payment_amounts(data)

    payment_info = BillingPaymentInfo(
        provider_payment_id=payment_id,
        amount_minor=amount,
        tax_minor=tax,
        currency=currency,
        purpose="subscription" if subscription_id else "credit_topup",
        status="succeeded",
        refs=refs,
    )

    kw: dict[str, Any] = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.payment_succeeded,
        "payment": payment_info,
    }
    if subscription_id:
        kw["subscription"] = BillingSubscriptionInfo(
            provider_subscription_id=subscription_id,
            cycle_payment=_payment_cycle(data, subscription_id, succeeded=True),
            refs=refs,
            status=(
                BillingSubscriptionStatus.active
                if data.get("subscription_status") is None
                else _subscription_status(data.get("subscription_status"), logger)
            ),
            period_start=_optional_date(
                data.get("previous_billing_date"),
                "Dodo payment.previous_billing_date",
            ),
            period_end=_optional_date(
                data.get("next_billing_date"),
                "Dodo payment.next_billing_date",
            ),
        )
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_payment_failed(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    customer_info = _make_customer_info(data)
    payment_id = require_provider_string(data.get("payment_id"), "Dodo payment.payment_id")
    subscription_id = _payment_subscription_id(data)

    kw: dict[str, Any] = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.payment_failed,
    }
    if subscription_id:
        kw["subscription"] = BillingSubscriptionInfo(
            provider_subscription_id=subscription_id,
            cycle_payment=_payment_cycle(data, subscription_id, succeeded=False),
        )
    product_id = _product_id(data)
    amount, tax, currency = _payment_amounts(data)
    kw["payment"] = BillingPaymentInfo(
        provider_payment_id=payment_id,
        amount_minor=amount,
        tax_minor=tax,
        currency=currency,
        purpose="subscription" if subscription_id else "credit_topup",
        status="canceled" if event_type == "payment.cancelled" else "failed",
        refs=ProviderRef(product_id=product_id) if product_id else None,
    )
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_refund(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    customer_info = _make_customer_info(data)
    refund_id_value = data.get("refund_id")
    if refund_id_value is None:
        refund_id_value = data.get("id")
    refund_id = require_provider_string(refund_id_value, "Dodo refund.refund_id")
    payment_id = require_provider_string(data.get("payment_id"), "Dodo refund.payment_id")
    reason = data.get("reason")

    refund_info = BillingRefundInfo(
        provider_refund_id=refund_id,
        provider_payment_id=payment_id,
        amount_minor=require_minor_units(
            data.get("refund_amount", data.get("amount")),
            "Dodo refund.amount",
            positive=True,
        ),
        currency=require_currency(data.get("currency"), "Dodo refund.currency"),
        reason=optional_provider_string(reason, "Dodo refund.reason"),
        status="succeeded" if event_type == "refund.succeeded" else "failed",
    )

    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": (
            BillingEventType.refund_created if event_type == "refund.succeeded" else BillingEventType.refund_failed
        ),
        "refund": refund_info,
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_dispute_created(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    customer_info = _make_customer_info(data)
    dispute_id_value = data.get("dispute_id")
    if dispute_id_value is None:
        dispute_id_value = data.get("id")
    dispute_id = require_provider_string(dispute_id_value, "Dodo dispute.dispute_id")
    payment_id = require_provider_string(data.get("payment_id"), "Dodo dispute.payment_id")
    reason = data.get("reason")

    dispute_info = BillingDisputeInfo(
        provider_dispute_id=dispute_id,
        provider_payment_id=payment_id,
        status=_dispute_status(event_type),
        reason=optional_provider_string(reason, "Dodo dispute.reason"),
    )

    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.dispute_created,
        "dispute": dispute_info,
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


async def _handle_dispute_closed(
    event_type: str,
    data: dict[str, Any],
    account_id: str | None,
    metadata: dict[str, str],
    event_timestamp: object,
    sink: BillingEventSink,
    _logger: ProviderLogger,
) -> None:
    customer_info = _make_customer_info(data)
    dispute_id_value = data.get("dispute_id")
    if dispute_id_value is None:
        dispute_id_value = data.get("id")
    dispute_id = require_provider_string(dispute_id_value, "Dodo dispute.dispute_id")
    payment_id = require_provider_string(data.get("payment_id"), "Dodo dispute.payment_id")
    reason = data.get("reason")

    dispute_info = BillingDisputeInfo(
        provider_dispute_id=dispute_id,
        provider_payment_id=payment_id,
        status=_dispute_status(event_type),
        reason=optional_provider_string(reason, "Dodo dispute.reason"),
    )

    kw = {
        **_base_event(data, customer_info, event_type, event_timestamp, metadata),
        "event_type": BillingEventType.dispute_closed,
        "dispute": dispute_info,
    }
    call_billing_event_sink(sink, BillingEvent(**_with_account(kw, account_id)))


_EVENT_HANDLERS: dict[str, DodoEventHandler] = {
    "subscription.active": _handle_subscription_active,
    "subscription.renewed": _handle_subscription_renewed,
    "subscription.cancelled": _handle_subscription_cancelled,
    "subscription.expired": _handle_subscription_expired,
    "subscription.failed": _handle_subscription_failed,
    "subscription.on_hold": _handle_subscription_on_hold,
    "subscription.paused": _handle_subscription_paused,
    "subscription.updated": _handle_subscription_updated_event,
    "subscription.plan_changed": _handle_subscription_plan_changed,
    "payment.succeeded": _handle_payment_succeeded,
    "payment.failed": _handle_payment_failed,
    "payment.cancelled": _handle_payment_failed,
    "refund.succeeded": _handle_refund,
    "refund.failed": _handle_refund,
    "dispute.opened": _handle_dispute_created,
    "dispute.won": _handle_dispute_closed,
    "dispute.lost": _handle_dispute_closed,
    "dispute.accepted": _handle_dispute_closed,
    "dispute.cancelled": _handle_dispute_closed,
    "dispute.challenged": _handle_dispute_created,
    "dispute.expired": _handle_dispute_closed,
}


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

    handler = _EVENT_HANDLERS.get(event_type)
    if handler is None:
        logger.debug("Unhandled Dodo webhook event type", {"type": event_type})
        return

    await handler(event_type, data, account_id, metadata, event_timestamp, sink, logger)

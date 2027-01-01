"""Paddle Billing provider using the official synchronous SDK off the event loop."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from time import time
from urllib.parse import urlsplit

from paddle_billing import Client
from paddle_billing.Entities.Shared import Checkout, CollectionMode, CustomData
from paddle_billing.Entities.Subscription import Subscription
from paddle_billing.Entities.SubscriptionPreview import SubscriptionPreview
from paddle_billing.Entities.Subscriptions import (
    SubscriptionEffectiveFrom,
    SubscriptionOnPaymentFailure,
    SubscriptionProrationBillingMode,
)
from paddle_billing.Exceptions.ApiError import ApiError
from paddle_billing.Notifications import PaddleSignature, Secret
from paddle_billing.Resources.CustomerPortalSessions.Operations import CreateCustomerPortalSession
from paddle_billing.Resources.Customers.Operations import CreateCustomer
from paddle_billing.Resources.Subscriptions.Operations import (
    CancelSubscription,
    PreviewUpdateSubscription,
    UpdateSubscription,
)
from paddle_billing.Resources.Subscriptions.Operations.Update import SubscriptionUpdateItem
from paddle_billing.Resources.Transactions.Operations import CreateTransaction
from paddle_billing.Resources.Transactions.Operations.Create import TransactionCreateItem
from paddle_billing.Undefined import Undefined

from bursar.billing.contracts import BillingEventSink
from bursar.errors import ProviderCapabilityNotSupportedError, ProviderResponseError
from bursar.providers._shared import require_minor_units, require_provider_string
from bursar.providers.paddle.event_mapper import handle_paddle_billing_event
from bursar.providers.types import (
    ChangePlanLineItem,
    ChangePlanParams,
    ChangePlanPreview,
    ChangePlanResult,
    CheckoutParams,
    CheckoutPaymentStatus,
    CheckoutSessionResult,
    CheckoutSessionStatus,
    CreateCustomerParams,
    CreateCustomerResult,
    InvoiceDocumentReference,
    PaymentMethodInfo,
    PortalParams,
    PreviewChangePlanParams,
    ProviderLogger,
    ProviderUrlResult,
    UpdatePaymentMethodParams,
    WebhookRequest,
    WebhookResult,
    deduplicate_payment_methods,
    normalize_provider_logger,
)
from bursar.shared.idempotency import require_stable_key

_STATUSES: dict[str, CheckoutPaymentStatus] = {
    "completed": "succeeded",
    "paid": "processing",
    "canceled": "cancelled",
    "past_due": "failed",
    "draft": "requires_customer_action",
    "ready": "requires_customer_action",
    "billed": "requires_customer_action",
}


def _identifier(value: str, prefix: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(rf"{prefix}_[a-z0-9]+", value):
        raise ValueError(f"Invalid Paddle {prefix} identifier")
    return value


def _url(value: str | None, operation: str) -> str:
    parsed = urlsplit(value or "")
    if value is None or parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise ProviderResponseError("paddle", operation, details={"field": "url"})
    return value


def _verify(req: WebhookRequest, secret: Secret) -> bool:
    headers = [v for k, v in req.headers.items() if k.lower() == "paddle-signature"]
    if len(headers) != 1:
        return False
    # The SDK ignores fields without an equals sign. Reject malformed fields
    # even when a second, valid digest is present during secret rotation.
    fields = [part.strip() for part in headers[0].split(";")]
    if not all(re.fullmatch(r"ts=[1-9][0-9]*|h1=[a-f0-9]{64}", part) for part in fields):
        return False
    signature = ";".join(fields)
    try:
        # Keep the five-second replay window mandatory even in processes that
        # set TEST_MODE, which can disable drift protection in SDK Verifier.
        timestamp, _ = PaddleSignature.parse(signature)
        if signature.count("ts=") != 1 or abs(int(time()) - timestamp) > 5:
            return False
        return PaddleSignature().verify(signature, req.raw_body, secret)
    except (ValueError, TypeError):
        return False


def _preview(preview: SubscriptionPreview) -> ChangePlanPreview:
    immediate = preview.immediate_transaction
    totals = immediate.details.totals if immediate else None
    recurring = preview.recurring_transaction_details
    currency = preview.currency_code.value
    if not recurring or recurring.totals.currency_code != currency or (totals and totals.currency_code != currency):
        raise ValueError("Missing or inconsistent Paddle recurring totals")
    settlement = require_minor_units(totals.grand_total, "grand_total") if totals else 0
    tax = require_minor_units(totals.grand_total_tax, "grand_total_tax") if totals else 0
    if tax > settlement:
        raise ValueError("Paddle tax exceeds settlement")
    items = []
    for line in immediate.details.line_items if immediate else []:
        rate = line.proration.rate if line.proration else "1"
        if not re.fullmatch(r"(?:0(?:\.[0-9]+)?|1(?:\.0+)?)", rate):
            raise ValueError("Invalid Paddle proration rate")
        items.append(
            ChangePlanLineItem(
                product_id=_identifier(require_provider_string(line.price_id, "price_id"), "pri"),
                name=line.product.name,
                unit_price=require_minor_units(line.unit_totals.subtotal, "unit_totals.subtotal"),
                quantity=line.quantity,
                proration_factor=float(rate),
                currency=currency,
                tax=require_minor_units(line.totals.tax, "totals.tax"),
                subtotal=require_minor_units(line.totals.subtotal, "totals.subtotal"),
            )
        )
    return ChangePlanPreview(
        total_amount=require_minor_units(totals.total, "total") if totals else 0,
        settlement_amount=settlement,
        tax_amount=tax,
        customer_credits=require_minor_units(totals.credit, "credit") if totals else 0,
        recurring_amount=require_minor_units(recurring.totals.total, "recurring.total"),
        recurring_currency=currency,
        effective_at=(immediate.billing_period.starts_at if immediate else datetime.now(UTC)).isoformat(),
        next_billing_date=preview.next_billed_at.isoformat() if preview.next_billed_at else None,
        currency=currency,
        line_items=items,
    )


async def _subscription(client: Client, subscription_id: str) -> Subscription:
    current = await asyncio.to_thread(client.subscriptions.get, _identifier(subscription_id, "sub"))
    if current.id != subscription_id:
        raise ProviderResponseError("paddle", "get_subscription", details={"field": "id"})
    return current


def _proration_mode(mode: str) -> SubscriptionProrationBillingMode:
    return SubscriptionProrationBillingMode(
        "prorated_immediately" if mode == "prorated_immediately_keep_cycle" else mode
    )


async def _plan_update(
    client: Client, params: PreviewChangePlanParams | ChangePlanParams
) -> tuple[SubscriptionUpdateItem, CustomData | Undefined]:
    # Delaying the invoice in Paddle still changes the items immediately.
    if params.effective_at == "next_billing_date":
        raise ProviderCapabilityNotSupportedError("paddle", "requested plan change policy")
    current = await _subscription(client, params.provider_subscription_id)
    # Paddle replaces the entire items array. Refuse to remove add-ons or
    # silently reset an existing seat count to one.
    if (
        len(current.items) != 1
        or not current.items[0].recurring
        or current.items[0].quantity != 1
        or params.quantity != 1
    ):
        raise ProviderCapabilityNotSupportedError("paddle", "multi-item subscription changes")
    item = SubscriptionUpdateItem(price_id=_identifier(params.product_id, "pri"), quantity=1)
    if not isinstance(params, ChangePlanParams) or not params.metadata:
        return item, Undefined()
    existing = current.custom_data.data if current.custom_data else {}
    if not isinstance(existing, dict):
        raise ProviderResponseError("paddle", "change_plan", details={"field": "custom_data"})
    return item, CustomData({**existing, **params.metadata})


class PaddleProvider:
    """Pass a client factory for the tenant's Paddle environment and a destination secret."""

    provider = "paddle"

    def __init__(
        self,
        *,
        event_sink: BillingEventSink,
        webhook_secret: str,
        get_client: Callable[[], Client],
        checkout_url: str | None = None,
        logger: ProviderLogger | None = None,
    ) -> None:
        if not webhook_secret.strip():
            raise ValueError("webhook_secret must not be empty")
        self._sink = event_sink
        self._secret = Secret(webhook_secret)
        self._get_client = get_client
        self._checkout_url = _url(checkout_url, "checkout_url") if checkout_url is not None else None
        self._logger = normalize_provider_logger(logger)

    async def handle_webhook(self, req: WebhookRequest) -> WebhookResult:
        if not _verify(req, self._secret):
            self._logger.warning("Paddle webhook verification failed")
            return WebhookResult(
                received=False, retryable=False, provider=self.provider, event_id=None, event_type=None
            )
        event = json.loads(req.raw_body)
        if not isinstance(event, dict) or not isinstance(event.get("data"), dict):
            raise ValueError("Invalid Paddle notification")
        event_id = require_provider_string(event.get("event_id"), "Paddle event_id")
        event_type = require_provider_string(event.get("event_type"), "Paddle event_type")
        await handle_paddle_billing_event(
            event_id=event_id,
            event_type=event_type,
            occurred_at=require_provider_string(event.get("occurred_at"), "Paddle occurred_at"),
            data=event["data"],
            sink=self._sink,
        )
        return WebhookResult(
            received=True, retryable=False, provider=self.provider, event_id=event_id, event_type=event_type
        )

    async def create_checkout_session(self, params: CheckoutParams) -> CheckoutSessionResult:
        client = self._get_client()
        price = await asyncio.to_thread(client.prices.get, _identifier(params.product_id, "pri"))
        if price.id != params.product_id or price.status != "active":
            raise ProviderResponseError("paddle", "get_price")
        subscription = params.type == "subscription"
        if (price.billing_cycle is not None) != subscription or (subscription and params.quantity not in (None, 1)):
            raise ValueError("Paddle price or quantity does not match the checkout kind")
        # Trial terms are defined on the Paddle price. Bursar only represents free trials.
        trial = price.trial_period
        if params.trial is None:
            if trial is not None:
                raise ValueError("Unexpected Paddle trial")
        elif (
            not subscription
            or trial is None
            or trial.interval != params.trial.unit
            or trial.frequency != params.trial.count
            or trial.unit_price is not None
            or trial.unit_price_overrides
        ):
            raise ValueError("Paddle trial must match the catalog")
        operation = CreateTransaction(
            items=[TransactionCreateItem(price_id=price.id, quantity=params.quantity or 1)],
            custom_data=CustomData({**params.metadata, "bursar_account_id": params.account_id}),
            collection_mode=CollectionMode.Automatic,
            customer_id=_identifier(params.customer_id, "ctm") if params.customer_id else Undefined(),
            checkout=Checkout(self._checkout_url) if self._checkout_url else Undefined(),
        )
        transaction = await asyncio.to_thread(client.transactions.create, operation)
        if transaction.customer_id is not None and transaction.customer_id != params.customer_id:
            raise ProviderResponseError("paddle", "create_checkout_session", details={"field": "customer_id"})
        return CheckoutSessionResult(
            url=_url(transaction.checkout.url if transaction.checkout else None, "create_checkout_session"),
            provider_session_id=_identifier(transaction.id, "txn"),
            customer_id=params.customer_id,
        )

    async def get_checkout_session_status(self, provider_session_id: str) -> CheckoutSessionStatus | None:
        try:
            transaction = await asyncio.to_thread(
                self._get_client().transactions.get, _identifier(provider_session_id, "txn")
            )
        except ApiError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            raise
        status = _STATUSES.get(transaction.status.value)
        if transaction.id != provider_session_id or status is None:
            raise ProviderResponseError("paddle", "get_checkout_session_status")
        return CheckoutSessionStatus(payment_status=status)

    async def create_customer(self, params: CreateCustomerParams) -> CreateCustomerResult:
        customer = await asyncio.to_thread(
            self._get_client().customers.create,
            CreateCustomer(email=params.email, name=params.name, custom_data=CustomData(params.metadata)),
        )
        return CreateCustomerResult(customer_id=_identifier(customer.id, "ctm"))

    async def _portal(
        self, customer_id: str, subscription_id: str | None = None, *, view_subscription: bool = False
    ) -> ProviderUrlResult:
        operation = CreateCustomerPortalSession(
            subscription_ids=[_identifier(subscription_id, "sub")] if subscription_id else Undefined()
        )
        session = await asyncio.to_thread(
            self._get_client().customer_portal_sessions.create, _identifier(customer_id, "ctm"), operation
        )
        if session.customer_id != customer_id:
            raise ProviderResponseError("paddle", "create_customer_portal_session")
        if subscription_id is None:
            return ProviderUrlResult(url=_url(session.urls.general.overview, "create_customer_portal_session"))
        operation_name = (
            "create_subscription_portal_session" if view_subscription else "create_update_payment_method_session"
        )
        for link in session.urls.subscriptions:
            if link.id == subscription_id:
                return ProviderUrlResult(
                    url=_url(
                        link.view_subscription if view_subscription else link.update_subscription_payment_method,
                        operation_name,
                    )
                )
        raise ProviderResponseError("paddle", operation_name)

    async def create_customer_portal_session(self, params: PortalParams) -> ProviderUrlResult:
        return await self._portal(params.customer_id)

    async def create_update_payment_method_session(self, params: UpdatePaymentMethodParams) -> ProviderUrlResult:
        return await self._portal(params.customer_id, params.subscription_id)

    async def create_subscription_portal_session(self, params: UpdatePaymentMethodParams) -> ProviderUrlResult:
        return await self._portal(params.customer_id, params.subscription_id, view_subscription=True)

    async def list_payment_methods(self, customer_id: str) -> list[PaymentMethodInfo]:
        client = self._get_client()

        def cards() -> list[PaymentMethodInfo]:
            result = []
            for method in client.payment_methods.list(_identifier(customer_id, "ctm")):
                if method.customer_id != customer_id:
                    raise ProviderResponseError("paddle", "list_payment_methods")
                if method.type != "card":
                    continue
                card = method.card
                if card is None or card.expiry_year < 1000:
                    raise ProviderResponseError("paddle", "list_payment_methods", details={"field": "card"})
                result.append(
                    PaymentMethodInfo(
                        id=_identifier(method.id, "paymtd"),
                        last4=card.last4,
                        brand=card.type.value,
                        expiry_month=card.expiry_month,
                        expiry_year=card.expiry_year,
                    )
                )
            return deduplicate_payment_methods(result)

        # Iteration also performs network I/O when the SDK fetches another page.
        return await asyncio.to_thread(cards)

    async def get_invoice_url(self, document: InvoiceDocumentReference) -> ProviderUrlResult | None:
        transaction_id = document.provider_invoice_id or document.provider_payment_id
        if not transaction_id:
            return None
        if document.provider_payment_id and document.provider_payment_id != transaction_id:
            raise ValueError("Paddle invoice and payment must identify the same transaction")
        pdf = await asyncio.to_thread(
            self._get_client().transactions.get_invoice_pdf, _identifier(transaction_id, "txn")
        )
        return ProviderUrlResult(url=_url(pdf.url, "get_invoice_url"))

    async def cancel_subscription(self, subscription_id: str, idempotency_key: str) -> None:
        require_stable_key(idempotency_key)
        client = self._get_client()
        current = await _subscription(client, subscription_id)
        if current.status == "canceled" or (current.scheduled_change and current.scheduled_change.action == "cancel"):
            return
        if current.scheduled_change or current.status == "paused":
            raise ProviderCapabilityNotSupportedError("paddle", "cancel at next billing period")
        result = await asyncio.to_thread(
            client.subscriptions.cancel,
            subscription_id,
            CancelSubscription(effective_from=SubscriptionEffectiveFrom.NextBillingPeriod),
        )
        if result.id != subscription_id or not result.scheduled_change or result.scheduled_change.action != "cancel":
            raise ProviderResponseError("paddle", "cancel_subscription")

    async def reactivate_subscription(self, subscription_id: str, idempotency_key: str) -> None:
        require_stable_key(idempotency_key)
        client = self._get_client()
        current = await _subscription(client, subscription_id)
        if current.status in ("canceled", "paused"):
            raise ProviderCapabilityNotSupportedError("paddle", "reactivate inactive subscription")
        if current.scheduled_change is None:
            return
        if current.scheduled_change.action != "cancel":
            raise ProviderCapabilityNotSupportedError("paddle", "clear unrelated scheduled change")
        result = await asyncio.to_thread(
            client.subscriptions.update, subscription_id, UpdateSubscription(scheduled_change=None)
        )
        if result.id != subscription_id or result.scheduled_change:
            raise ProviderResponseError("paddle", "reactivate_subscription")

    async def change_plan(self, params: ChangePlanParams) -> ChangePlanResult:
        client = self._get_client()
        item, metadata = await _plan_update(client, params)
        operation = UpdateSubscription(
            items=[item],
            proration_billing_mode=_proration_mode(params.proration_billing_mode),
            on_payment_failure=SubscriptionOnPaymentFailure(params.on_payment_failure or "prevent_change"),
            custom_data=metadata,
        )
        result = await asyncio.to_thread(client.subscriptions.update, params.provider_subscription_id, operation)
        if (
            result.id != params.provider_subscription_id
            or len(result.items) != 1
            or result.items[0].price.id != params.product_id
            or result.items[0].quantity != 1
        ):
            raise ProviderResponseError("paddle", "change_plan")
        return ChangePlanResult()

    async def preview_change_plan(self, params: PreviewChangePlanParams) -> ChangePlanPreview:
        client = self._get_client()
        item, _ = await _plan_update(client, params)
        operation = PreviewUpdateSubscription(
            items=[item],
            proration_billing_mode=_proration_mode(params.proration_billing_mode),
        )
        preview = await asyncio.to_thread(
            client.subscriptions.preview_update, params.provider_subscription_id, operation
        )
        try:
            return _preview(preview)
        except ValueError as error:
            raise ProviderResponseError("paddle", "preview_change_plan", cause=error) from error

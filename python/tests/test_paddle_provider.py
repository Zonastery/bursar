"""Exercise the official Paddle SDK's wire format against an in-memory transport."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from paddle_billing import Client, Environment, Options
from paddle_billing.Exceptions.ApiError import ApiError
from requests import PreparedRequest, Response, Session

from bursar.errors import ProviderCapabilityNotSupportedError, ProviderResponseError
from bursar.providers import (
    ChangePlanParams,
    CheckoutParams,
    CreateCustomerParams,
    InvoiceDocumentReference,
    PaddleProvider,
    PaymentMethodSetupProvider,
    PaymentProvider,
    PortalParams,
    PreviewChangePlanParams,
    SavedPaymentChargeProvider,
    ScheduledPlanChangeCancellationProvider,
    UpdatePaymentMethodParams,
)
from bursar.shared.provider_rejection import is_definitive_provider_rejection

TIME = "2026-06-01T00:00:00Z"
DATES = {"created_at": TIME, "updated_at": TIME}
PERIOD = {"starts_at": TIME, "ends_at": "2026-07-01T00:00:00Z"}
CYCLE = {"interval": "month", "frequency": 1}
URL = "https://checkout.example.com/pay"
FIXTURE = Path(__file__).parents[2] / "tests/parity/paddle_webhooks.json"


def _transaction():
    data = json.loads(FIXTURE.read_text())["topup"]["data"]
    data.update(checkout={"url": URL + "?_ptxn=txn_one"}, id="txn_one", status="ready", customer_id="ctm_one")
    data["items"][0]["price"].update(**DATES, id="pri_one")
    data["details"]["line_items"][0]["product"].update(**DATES, status="active", tax_category="standard")
    return data


def _subscription():
    transaction = _transaction()
    item = transaction["items"][0]
    item["price"]["billing_cycle"] = CYCLE
    item.update(
        **DATES, quantity=1, recurring=True, status="active", product=transaction["details"]["line_items"][0]["product"]
    )
    return {
        "id": "sub_one",
        "status": "active",
        "customer_id": "ctm_one",
        "address_id": "add_one",
        "currency_code": "USD",
        "collection_mode": "automatic",
        "items": [item],
        "billing_cycle": CYCLE,
        **DATES,
        "next_billed_at": PERIOD["ends_at"],
    }


class Transport(Session):
    def __init__(self):
        super().__init__()
        self.responses = []
        self.calls = []

    def send(self, request: PreparedRequest, **kwargs) -> Response:
        assert request.url
        parsed = urlsplit(request.url)
        assert parsed.hostname == "sandbox-api.paddle.com"
        assert request.body is None or isinstance(request.body, str | bytes)
        self.calls.append((request.method, parsed.path, json.loads(request.body) if request.body else None))
        response = Response()
        response.request = request
        response.url = request.url
        response.status_code, body = self.responses.pop(0)
        response._content = json.dumps(body).encode()
        return response

    def enqueue(self, *responses):
        self.responses.extend((200, {"data": data}) for data in responses)


@pytest.fixture
def transport():
    with Transport() as session:
        yield session


@pytest.fixture
def provider(transport):
    client = Client("sandbox", options=Options(Environment.SANDBOX), http_client=transport)
    return PaddleProvider(event_sink=Mock(), webhook_secret="destination", get_client=lambda: client, checkout_url=URL)


def _checkout(**overrides):
    return CheckoutParams.model_validate(
        {
            "account_id": "account",
            "customer_id": "ctm_one",
            "product_id": "pri_one",
            "quantity": 2,
            "type": "credit_pack",
            "idempotency_key": "checkout",
            "return_url": URL,
            "cancel_url": URL,
            "metadata": {"checkout_intent_id": "intent", "bursar_account_id": "untrusted"},
            **overrides,
        }
    )


async def test_checkout_and_capabilities(provider, transport):
    assert isinstance(provider, PaymentProvider)
    assert not isinstance(
        provider, (SavedPaymentChargeProvider, ScheduledPlanChangeCancellationProvider, PaymentMethodSetupProvider)
    )
    transaction = _transaction()
    transport.enqueue(transaction["items"][0]["price"], transaction)
    result = await provider.create_checkout_session(_checkout())
    assert result.url == transaction["checkout"]["url"]
    assert result.provider_session_id == "txn_one"
    assert transport.calls == [
        ("GET", "/prices/pri_one", None),
        (
            "POST",
            "/transactions",
            {
                "items": [{"price_id": "pri_one", "quantity": 2}],
                "customer_id": "ctm_one",
                "collection_mode": "automatic",
                "custom_data": {"bursar_account_id": "account", "checkout_intent_id": "intent"},
                "checkout": {"url": URL},
            },
        ),
    ]


async def test_trial_price_must_match_the_request(provider, transport):
    transaction = _transaction()
    price = transaction["items"][0]["price"]
    price.update(billing_cycle=CYCLE, trial_period={"frequency": 2, "interval": "week"})
    params = _checkout(type="subscription", quantity=1, trial={"unit": "week", "count": 2})
    transport.enqueue(price, transaction)
    await provider.create_checkout_session(params)
    assert transport.calls[-1][2]["items"] == [{"price_id": "pri_one", "quantity": 1}]
    for trial in (None, {"unit": "week", "count": 1}):
        transport.enqueue(price)
        with pytest.raises(ValueError, match="trial"):
            await provider.create_checkout_session(_checkout(type="subscription", quantity=1, trial=trial))
    transport.enqueue(price)
    with pytest.raises(ValueError, match="checkout kind"):
        await provider.create_checkout_session(_checkout())
    assert [method for method, _, _ in transport.calls].count("POST") == 1


async def test_checkout_rejects_missing_or_insecure_links(provider, transport):
    for checkout in (None, {"url": "http://checkout.example.com/pay"}):
        transaction = _transaction()
        transaction["checkout"] = checkout
        transport.enqueue(transaction["items"][0]["price"], transaction)
        with pytest.raises(ProviderResponseError):
            await provider.create_checkout_session(_checkout())


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("draft", "requires_customer_action"),
        ("ready", "requires_customer_action"),
        ("billed", "requires_customer_action"),
        ("completed", "succeeded"),
        ("paid", "processing"),
        ("past_due", "failed"),
        ("canceled", "cancelled"),
    ],
)
async def test_checkout_status(provider, transport, status, expected):
    transport.enqueue({**_transaction(), "status": status})
    assert (await provider.get_checkout_session_status("txn_one")).payment_status == expected
    assert transport.calls == [("GET", "/transactions/txn_one", None)]


async def test_checkout_status_errors(provider, transport):
    transport.responses.append(
        (404, {"error": {"type": "request_error", "code": "not_found", "detail": "missing", "documentation_url": URL}})
    )
    assert await provider.get_checkout_session_status("txn_one") is None
    transport.enqueue({**_transaction(), "status": "new_status"})
    with pytest.raises(ProviderResponseError):
        await provider.get_checkout_session_status("txn_one")
    with pytest.raises(ValueError, match="identifier"):
        await provider.get_checkout_session_status("txn_one/../customers")


async def test_customer_and_portal_links(provider, transport):
    customer = {
        "id": "ctm_one",
        "name": "Customer",
        "email": "user@example.com",
        "locale": "en",
        "status": "active",
        "marketing_consent": False,
        **DATES,
    }
    portal = {
        "id": "cpls_one",
        "customer_id": "ctm_one",
        "created_at": TIME,
        "urls": {
            "general": {"overview": URL},
            "subscriptions": [
                {
                    "id": "sub_one",
                    "cancel_subscription": URL,
                    "update_subscription_payment_method": URL + "/method",
                    "view_subscription": URL + "/view",
                }
            ],
        },
    }
    missing_view = {
        **portal,
        "urls": {
            **portal["urls"],
            "subscriptions": [{"id": "sub_one", "cancel_subscription": URL, "update_subscription_payment_method": URL}],
        },
    }
    transport.enqueue(customer, portal, portal, portal, portal, missing_view, portal, {"url": URL + "/pdf"})
    result = await provider.create_customer(
        CreateCustomerParams(
            email=customer["email"], name=customer["name"], metadata={"key": "value"}, idempotency_key="new"
        )
    )
    assert result.customer_id == "ctm_one"
    assert transport.calls[-1] == (
        "POST",
        "/customers",
        {"name": "Customer", "email": "user@example.com", "custom_data": {"key": "value"}},
    )
    link = await provider.create_customer_portal_session(PortalParams(customer_id="ctm_one", return_url=URL))
    assert link.url == URL
    assert transport.calls[-1] == ("POST", "/customers/ctm_one/portal-sessions", {})
    params = UpdatePaymentMethodParams(subscription_id="sub_one", customer_id="ctm_one", return_url=URL)
    assert (await provider.create_update_payment_method_session(params)).url == URL + "/method"
    assert transport.calls[-1][2] == {"subscription_ids": ["sub_one"]}
    assert (await provider.create_subscription_portal_session(params)).url == URL + "/view"
    assert transport.calls[-1][2] == {"subscription_ids": ["sub_one"]}
    with pytest.raises(ProviderResponseError):
        await provider.create_subscription_portal_session(params.model_copy(update={"subscription_id": "sub_other"}))
    with pytest.raises(ProviderResponseError):
        await provider.create_subscription_portal_session(params)
    with pytest.raises(ProviderResponseError):
        await provider.create_update_payment_method_session(params.model_copy(update={"subscription_id": "sub_other"}))
    assert (await provider.get_invoice_url(InvoiceDocumentReference(provider_payment_id="txn_one"))).url == URL + "/pdf"
    assert transport.calls[-1] == ("GET", "/transactions/txn_one/invoice", None)
    assert await provider.get_invoice_url(InvoiceDocumentReference()) is None
    with pytest.raises(ValueError, match="same transaction"):
        await provider.get_invoice_url(
            InvoiceDocumentReference(provider_payment_id="txn_one", provider_invoice_id="txn_other")
        )


async def test_payment_method_pages_and_display_safe_card_fields(provider, transport):
    base = {
        "id": "paymtd_one",
        "customer_id": "ctm_one",
        "address_id": "add_one",
        "origin": "saved_during_purchase",
        "saved_at": TIME,
        "updated_at": TIME,
    }
    card = {
        **base,
        "type": "card",
        "card": {"type": "visa", "last4": "1234", "expiry_month": 3, "expiry_year": 2030, "cardholder_name": "private"},
    }
    transport.responses.append(
        (
            200,
            {
                "data": [{**base, "type": "paypal"}],
                "meta": {
                    "pagination": {
                        "has_more": True,
                        "next": "https://sandbox-api.paddle.com/customers/ctm_one/payment-methods?after=next",
                    }
                },
            },
        )
    )
    transport.enqueue([card, {**card, "id": "paymtd_two"}])
    methods = await provider.list_payment_methods("ctm_one")
    assert len(transport.calls) == 2
    assert [method.model_dump() for method in methods] == [
        {
            "id": "paymtd_one",
            "brand": "visa",
            "last4": "1234",
            "expiry_month": 3,
            "expiry_year": 2030,
            "is_default": False,
        }
    ]


async def test_cancel_reactivate_preserve_unrelated_changes(provider, transport):
    active = _subscription()
    cancelling = {**active, "scheduled_change": {"action": "cancel", "effective_at": TIME}}
    pausing = {**active, "scheduled_change": {"action": "pause", "effective_at": TIME}}
    transport.enqueue(active, cancelling, cancelling, cancelling, active, pausing, pausing)
    await provider.cancel_subscription("sub_one", "cancel")
    assert transport.calls[-1] == ("POST", "/subscriptions/sub_one/cancel", {"effective_from": "next_billing_period"})
    await provider.cancel_subscription("sub_one", "cancel")
    assert transport.calls[-1][0] == "GET"
    await provider.reactivate_subscription("sub_one", "keep")
    assert transport.calls[-1] == ("PATCH", "/subscriptions/sub_one", {"scheduled_change": None})
    with pytest.raises(ProviderCapabilityNotSupportedError):
        await provider.reactivate_subscription("sub_one", "keep")
    assert transport.calls[-1][0] == "GET"
    with pytest.raises(ProviderCapabilityNotSupportedError):
        await provider.cancel_subscription("sub_one", "cancel")


@pytest.mark.parametrize("mode", ["prorated_immediately", "prorated_immediately_keep_cycle", "do_not_bill"])
async def test_plan_change_preview_and_update(provider, transport, mode):
    active = _subscription()
    details = _transaction()["details"]
    details["totals"].update(credit="120", grand_total="1080", grand_total_tax="180")
    preview = {
        **active,
        "immediate_transaction": {"details": details, "billing_period": PERIOD},
        "recurring_transaction_details": details,
    }
    updated = _subscription()
    updated["items"][0]["price"]["id"] = "pri_new"
    active["custom_data"] = {"retained": "value", "plan_slug": "starter"}
    transport.enqueue(active, preview, active, updated)
    preview_params = PreviewChangePlanParams(
        provider_subscription_id="sub_one", product_id="pri_new", proration_billing_mode=mode
    )
    quote = await provider.preview_change_plan(preview_params)
    assert (quote.total_amount, quote.settlement_amount, quote.tax_amount, quote.customer_credits) == (
        1200,
        1080,
        180,
        120,
    )
    assert quote.recurring_amount == 1200 and quote.line_items[0].unit_price == 500
    body = {
        "items": [{"price_id": "pri_new", "quantity": 1}],
        "proration_billing_mode": "do_not_bill" if mode == "do_not_bill" else "prorated_immediately",
    }
    assert transport.calls[-1] == ("PATCH", "/subscriptions/sub_one/preview", body)
    await provider.change_plan(
        _plan("upgrade", metadata={"plan_slug": "pro"}).model_copy(update={"proration_billing_mode": mode})
    )
    assert transport.calls[-1] == (
        "PATCH",
        "/subscriptions/sub_one",
        {**body, "custom_data": {"plan_slug": "pro", "retained": "value"}, "on_payment_failure": "prevent_change"},
    )
    updated["items"][0]["quantity"] = 2
    transport.enqueue(active, updated)
    with pytest.raises(ProviderResponseError):
        await provider.change_plan(_plan("unexpected-quantity"))
    with pytest.raises(ProviderCapabilityNotSupportedError):
        await provider.preview_change_plan(preview_params.model_copy(update={"effective_at": "next_billing_date"}))
    transport.enqueue({**active, "items": active["items"] * 2})
    with pytest.raises(ProviderCapabilityNotSupportedError):
        await provider.change_plan(_plan("multi"))
    assert transport.calls[-1][0] == "GET"


async def test_reject_paid_trial_and_unexpected_price(provider, transport):
    price = _transaction()["items"][0]["price"]
    price.update(
        billing_cycle=CYCLE,
        trial_period={"interval": "day", "frequency": 7, "unit_price": {"amount": "100", "currency_code": "USD"}},
    )
    transport.enqueue(price)
    with pytest.raises(ValueError, match="trial"):
        await provider.create_checkout_session(
            _checkout(type="subscription", quantity=1, trial={"unit": "day", "count": 7})
        )
    transport.enqueue({**price, "id": "pri_other"})
    with pytest.raises(ProviderResponseError):
        await provider.create_checkout_session(_checkout())
    assert [method for method, _, _ in transport.calls] == ["GET", "GET"]


def _plan(idempotency_key: str = "change", *, metadata: dict[str, str] | None = None) -> ChangePlanParams:
    return ChangePlanParams(
        provider_subscription_id="sub_one",
        product_id="pri_new",
        proration_billing_mode="prorated_immediately",
        idempotency_key=idempotency_key,
        metadata=metadata,
    )


async def test_preserve_seats_and_require_confirmed_mutation(provider, transport):
    current = _subscription()
    seats = _subscription()
    seats["items"][0]["quantity"] = 2
    transport.enqueue(seats, current, current, current)
    with pytest.raises(ProviderCapabilityNotSupportedError):
        await provider.change_plan(_plan())
    with pytest.raises(ProviderCapabilityNotSupportedError):
        await provider.change_plan(_plan().model_copy(update={"quantity": 2}))
    assert [method for method, _, _ in transport.calls] == ["GET", "GET"]
    with pytest.raises(ProviderResponseError):
        await provider.change_plan(_plan())
    assert transport.calls[-1][0] == "PATCH"


async def test_cancellation_responses_must_match_requested_change(provider, transport):
    current = _subscription()
    cancelling = {**current, "scheduled_change": {"action": "cancel", "effective_at": TIME}}
    transport.enqueue(current, current, cancelling, cancelling)
    with pytest.raises(ProviderResponseError):
        await provider.cancel_subscription("sub_one", "cancel")
    with pytest.raises(ProviderResponseError):
        await provider.reactivate_subscription("sub_one", "keep")


@pytest.mark.parametrize(("status", "rejected"), [(400, True), (409, False), (429, False), (500, False)])
async def test_official_api_error_allows_only_definitive_compensation(provider, transport, status, rejected):
    transport.enqueue(_subscription())
    transport.responses.append(
        (
            status,
            {
                "error": {
                    "type": "request_error",
                    "code": "subscription_not_allowed",
                    "detail": "failed",
                    "documentation_url": URL,
                }
            },
        )
    )
    with pytest.raises(ApiError) as exc:
        await provider.change_plan(_plan())
    assert is_definitive_provider_rejection(exc.value) == rejected


@pytest.mark.parametrize("invalid", ["currency", "tax", "rate", "recurring"])
async def test_invalid_preview_cannot_be_confirmed(provider, transport, invalid):
    current = _subscription()
    details = _transaction()["details"]
    if invalid == "currency":
        details["totals"]["currency_code"] = "EUR"
    if invalid == "tax":
        details["totals"]["grand_total_tax"] = "1201"
    if invalid == "rate":
        details["line_items"][0]["proration"] = {"rate": "1.5", "billing_period": PERIOD}
    transport.enqueue(
        current,
        {
            **current,
            "immediate_transaction": {"details": details, "billing_period": PERIOD},
            "recurring_transaction_details": details if invalid != "recurring" else None,
        },
    )
    params = PreviewChangePlanParams(
        provider_subscription_id="sub_one", product_id="pri_new", proration_billing_mode="prorated_immediately"
    )
    with pytest.raises(ProviderResponseError):
        await provider.preview_change_plan(params)

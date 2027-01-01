"""Exercise the real Paddle SDK, commerce facade and tenant-scoped PostgreSQL ledger."""

from __future__ import annotations

import hmac
import json
import secrets
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import psycopg2
import pytest
from paddle_billing import Client, Environment, Options
from psycopg2.extras import Json
from requests import Response, Session

from bursar import Bursar, CommerceOptions, PostgresBillingStore, PostgresStore
from bursar.billing.contracts import CheckoutIntentCreate
from bursar.commerce import CheckoutConflictError, CommerceService, CreateCheckoutInput
from bursar.config import canonical_bursar_config_dict
from bursar.errors import StoreUnavailableError
from bursar.providers import PaddleProvider
from tests.conftest import TEST_TENANT_ID

pytestmark = pytest.mark.integration
EVENT = json.loads((Path(__file__).parents[2] / "tests/parity/paddle_webhooks.json").read_text())["topup"]
ACCOUNT = EVENT["data"]["custom_data"]["bursar_account_id"]
TRANSACTION = EVENT["data"]["id"]
PRICE = EVENT["data"]["items"][0]["price"]["id"]
MONTHLY = "pri_01h04vsc0qhwtsbsxh3422wjs4"
SECRET = secrets.token_hex(32)
CATALOG: dict[str, Any] = {
    "version": 1,
    "catalog": {"default_plan": "free"},
    "plans": {"free": {"display_name": "Free"}, "pro": {"display_name": "Pro", "rank": 1}},
    "credits": {"buckets": {"paid": {"priority": 10}}, "default_bucket": "paid"},
    "commerce": {
        "providers": {"paddle": {"type": "paddle"}},
        "offers": {
            "pack": {
                "type": "topup",
                "display_name": "Pack",
                "credits_per_unit": "100",
                "bucket": "paid",
                "quantity": {"minimum": 1, "maximum": 5, "default": 1},
                "price": {"amount_minor": 500, "currency": "USD", "tax_behavior": "exclusive"},
                "providers": {"paddle": {"price_id": PRICE}},
            },
            "monthly": {
                "type": "subscription",
                "display_name": "Monthly",
                "plan": "pro",
                "billing_interval": {"unit": "month"},
                "price": {"amount_minor": 1000, "currency": "USD"},
                "cycle_grant": {"bucket": "paid", "amount": "50", "renewal": "accumulate"},
                "providers": {"paddle": {"price_id": {"test": MONTHLY, "live": "pri_live"}}},
            },
        },
    },
}


@pytest.fixture
def billing(pg_database_url: str) -> Iterator[PostgresBillingStore]:
    with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as store:
        yield store


@pytest.fixture
def http() -> Mock:
    return Mock(spec=Session, headers={})


@pytest.fixture
def sdk(pg_store: PostgresStore, billing: PostgresBillingStore, http: Mock) -> Bursar:
    client = Client("test", options=Options(environment=Environment.SANDBOX), http_client=http)
    instance = Bursar(
        credit_store=pg_store,
        billing_store=billing,
        commerce_options=CommerceOptions(
            provider_environment="test",
            providers={
                "paddle": lambda context: PaddleProvider(
                    get_client=lambda: client, webhook_secret=SECRET, event_sink=context.event_sink
                )
            },
        ),
    )
    instance.catalog.publish_and_activate(CATALOG)
    return instance


def _checkout(offer: str) -> CreateCheckoutInput:
    return CreateCheckoutInput(
        subject_id=ACCOUNT,
        account_id=ACCOUNT,
        offer_key=offer,
        quantity=2 if offer == "pack" else 1,
        return_url="https://example.com/success",
        cancel_url="https://example.com/cancel",
        operation_key=f"checkout-{offer}",
    )


def _response(data: dict[str, Any]) -> Mock:
    return Mock(spec=Response, status_code=200, text=json.dumps({"data": data}))


async def _deliver(commerce: CommerceService, event: dict[str, Any]) -> None:
    body = json.dumps(event)
    timestamp = int(time.time())
    digest = hmac.digest(SECRET.encode(), f"{timestamp}:{body}".encode(), "sha256").hex()
    result = await commerce.handle_webhook(
        provider="paddle", raw_body=body, headers={"Paddle-Signature": f"ts={timestamp};h1={digest}"}
    )
    assert result.received and result.event_id == event["event_id"]


async def _open(commerce: CommerceService, http: Mock, offer: str) -> dict[str, Any]:
    event = deepcopy(EVENT)
    data = event["data"]
    price = data["items"][0]["price"]
    if offer == "monthly":
        price.update(
            id=MONTHLY,
            billing_cycle={"interval": "month", "frequency": 1},
            unit_price={"amount": "1000", "currency_code": "USD"},
        )
        data["items"][0]["quantity"] = 1
    url = f"https://example.com/pay?_ptxn={TRANSACTION}"
    draft = {**data, "status": "draft", "customer_id": None, "checkout": {"url": url}}
    http.request.side_effect = [_response(price), _response(draft), _response(draft)]
    checkout = await commerce.create_checkout(_checkout(offer))
    assert checkout.url == url
    assert await commerce.create_checkout(_checkout(offer)) == checkout
    assert [call.args[0] for call in http.request.call_args_list] == ["GET", "POST", "GET"]
    request = http.request.call_args_list[1]
    assert request.args[1] == "https://sandbox-api.paddle.com/transactions"
    payload = json.loads(request.kwargs["data"])
    assert payload["items"] == [{"price_id": price["id"], "quantity": data["items"][0]["quantity"]}]
    assert payload["custom_data"]["checkout_intent_id"] == checkout.intent_id
    assert payload["custom_data"]["bursar_account_id"] == ACCOUNT
    data["custom_data"] = payload["custom_data"]
    return event


@pytest.mark.asyncio
async def test_signed_topup_replay_and_partial_refund(sdk: Bursar, http: Mock, billing: PostgresBillingStore) -> None:
    commerce = sdk.require_commerce()
    event = await _open(commerce, http, "pack")
    intent = event["data"]["custom_data"]["checkout_intent_id"]
    forged = deepcopy(event)
    forged["data"]["id"] = "txn_01h04vsc0qhwtsbsxh3422wjs4"
    with pytest.raises(StoreUnavailableError):
        await _deliver(commerce, forged)
    assert commerce.get_checkout_status(intent, ACCOUNT).status == "pending"
    assert billing.get_billing_payment("paddle", forged["data"]["id"]) is None
    await _deliver(commerce, event)
    await _deliver(commerce, event)
    assert commerce.get_checkout_status(intent, ACCOUNT).status == "succeeded"
    assert billing.get_billing_customer("paddle", event["data"]["customer_id"]) == ACCOUNT
    payment = billing.get_billing_payment("paddle", TRANSACTION)
    assert payment and (payment.amount_minor, payment.tax_minor) == (1000, 200)
    assert sdk.credits.get_balance(ACCOUNT).balance == 200

    refund = {
        "event_id": "evt_01hv8x2acma2gz7he8kg2s0hnb",
        "event_type": "adjustment.created",
        "occurred_at": "2026-02-14T10:00:00Z",
        "data": {
            "id": "adj_01hv8x2acma2gz7he8kg2s0hnc",
            "action": "refund",
            "status": "pending_approval",
            "transaction_id": TRANSACTION,
            "totals": {"total": "600"},
            "currency_code": "USD",
        },
    }
    await _deliver(commerce, refund)
    assert sdk.credits.get_balance(ACCOUNT).balance == 200
    refund.update(
        event_id="evt_01hv8x2acma2gz7he8kg2s0hnd", event_type="adjustment.updated", occurred_at="2026-02-14T10:01:00Z"
    )
    refund["data"]["status"] = "approved"
    await _deliver(commerce, refund)
    await _deliver(commerce, refund)
    assert sdk.credits.get_balance(ACCOUNT).balance == 100


@pytest.mark.asyncio
async def test_receipt_before_lifecycle_then_renewal(sdk: Bursar, http: Mock, billing: PostgresBillingStore) -> None:
    commerce = sdk.require_commerce()
    event = await _open(commerce, http, "monthly")
    data = event["data"]
    now = datetime.now(UTC).replace(microsecond=0)
    data.update(
        subscription_id="sub_01hv8x2acma2gz7he8kg2s0hna",
        billing_period={"starts_at": now.isoformat(), "ends_at": (now + timedelta(days=30)).isoformat()},
    )
    event["occurred_at"] = (now + timedelta(seconds=1)).isoformat()
    with pytest.raises(StoreUnavailableError):
        await _deliver(commerce, event)
    assert billing.get_billing_payment("paddle", TRANSACTION) is None
    await _deliver(
        commerce,
        {
            "event_id": "evt_01hv8x2acma2gz7he8kg2s0hne",
            "event_type": "subscription.created",
            "occurred_at": now.isoformat(),
            "data": {
                "id": data["subscription_id"],
                "transaction_id": TRANSACTION,
                "customer_id": data["customer_id"],
                "items": data["items"],
                "billing_cycle": data["items"][0]["price"]["billing_cycle"],
                "current_billing_period": data["billing_period"],
                "custom_data": data["custom_data"],
                "status": "active",
            },
        },
    )
    assert sdk.credits.get_user_plan(ACCOUNT).plan_key == "pro"
    await _deliver(commerce, event)
    await _deliver(commerce, event)
    assert sdk.credits.get_balance(ACCOUNT).balance == 50
    assert billing.get_billing_payment("paddle", TRANSACTION) is not None
    event.update(event_id="evt_01hv8x2acma2gz7he8kg2s0hnf", occurred_at=(now + timedelta(days=30)).isoformat())
    data.update(
        id="txn_01hv8x2acma2gz7he8kg2s0hng",
        origin="subscription_recurring",
        billing_period={
            "starts_at": data["billing_period"]["ends_at"],
            "ends_at": (now + timedelta(days=60)).isoformat(),
        },
    )
    await _deliver(commerce, event)
    assert sdk.credits.get_balance(ACCOUNT).balance == 100
    invoices = billing.list_billing_invoices(ACCOUNT).items
    assert {row.provider_invoice_id for row in invoices} == {TRANSACTION, data["id"]}


@pytest.mark.asyncio
async def test_portal_effective_price_reconciliation(sdk: Bursar, http: Mock) -> None:
    catalog = deepcopy(CATALOG)
    catalog["plans"]["starter"] = {"display_name": "Starter", "rank": 0}
    catalog["commerce"]["offers"]["starter"] = {
        **deepcopy(catalog["commerce"]["offers"]["monthly"]),
        "display_name": "Starter",
        "plan": "starter",
        "providers": {"paddle": {"price_id": "pri_starter"}},
    }
    sdk.catalog.publish_and_activate(catalog)
    commerce = sdk.require_commerce()
    event = await _open(commerce, http, "monthly")
    data = event["data"]
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(days=30)
    lifecycle = {
        "event_id": "evt_created",
        "event_type": "subscription.created",
        "occurred_at": now.isoformat(),
        "data": {
            "id": "sub_01hv8x2acma2gz7he8kg2s0hna",
            "transaction_id": TRANSACTION,
            "customer_id": data["customer_id"],
            "items": deepcopy(data["items"]),
            "billing_cycle": data["items"][0]["price"]["billing_cycle"],
            "current_billing_period": {"starts_at": now.isoformat(), "ends_at": (now + timedelta(days=30)).isoformat()},
            "custom_data": data["custom_data"],
            "status": "active",
        },
    }
    await _deliver(commerce, lifecycle)
    lifecycle.update(
        event_id="evt_scheduled",
        event_type="subscription.updated",
        occurred_at=(now + timedelta(seconds=1)).isoformat(),
    )
    await _deliver(commerce, lifecycle)
    assert sdk.credits.get_user_plan(ACCOUNT).plan_key == "pro"
    lifecycle.update(event_id="evt_applied", occurred_at=(now + timedelta(days=30)).isoformat())
    lifecycle["data"]["current_billing_period"] = {
        "starts_at": (now + timedelta(days=30)).isoformat(),
        "ends_at": (now + timedelta(days=60)).isoformat(),
    }
    lifecycle["data"]["items"][0]["price"]["id"] = "pri_starter"
    await _deliver(commerce, lifecycle)
    assert sdk.credits.get_user_plan(ACCOUNT).plan_key == "starter"


@pytest.mark.asyncio
async def test_timeout_cannot_resend_a_transaction(sdk: Bursar, http: Mock) -> None:
    commerce = sdk.require_commerce()
    http.request.side_effect = [_response(EVENT["data"]["items"][0]["price"]), TimeoutError()]
    with pytest.raises(TimeoutError):
        await commerce.create_checkout(_checkout("pack"))
    with pytest.raises(CheckoutConflictError):
        await commerce.create_checkout(_checkout("pack"))
    assert http.request.call_count == 2


def test_atomic_dispatch_and_provider_binding(sdk: Bursar, billing: PostgresBillingStore) -> None:
    assert billing.resolve_billing_offer("paddle", price_id=MONTHLY)
    assert billing.resolve_billing_offer("paddle", price_id="pri_live") is None
    intent = sdk.require_billing().create_or_get_checkout_intent(
        CheckoutIntentCreate(
            account_id=ACCOUNT,
            subject_id=ACCOUNT,
            operation_key="race",
            provider="paddle",
            product_key="monthly",
            checkout_kind="subscription",
            request_digest="a" * 64,
            expires_at=(datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
        )
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(billing.claim_checkout_dispatch, [intent.id, intent.id]))
    assert sorted(results) == [False, True]


def test_sql_rejects_cross_provider_price_tag(pg_database_url: str) -> None:
    document = canonical_bursar_config_dict(CATALOG, "test")
    document["commerce"]["offers"]["pack"]["providers"]["paddle"]["type"] = "stripe_price"
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_client")
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        with pytest.raises(psycopg2.errors.InvalidParameterValue, match="incompatible catalog provider"):
            cursor.execute("SELECT * FROM bursar.publish_and_activate_catalog(1, %s, NULL, false)", (Json(document),))
        connection.rollback()


def test_paddle_customer_cannot_be_replaced_or_reassigned(pg_database_url: str) -> None:
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE bursar_client")
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        query = "SELECT bursar.upsert_billing_customer(%s, 'paddle', %s, %s)"
        customer = EVENT["data"]["customer_id"]
        cursor.execute(query, (ACCOUNT, customer, "buyer@example.com"))
        original = cursor.fetchone()
        cursor.execute(query, (ACCOUNT, customer, None))
        assert cursor.fetchone() == original
        other_account = "9201ad93-befe-44c3-9b2e-db8f32f26c1e"
        for account_id, customer_id in [(ACCOUNT, "ctm_other"), (other_account, customer)]:
            cursor.execute("SAVEPOINT conflicting_customer")
            with pytest.raises(psycopg2.errors.UniqueViolation):
                cursor.execute(query, (account_id, customer_id, None))
            cursor.execute("ROLLBACK TO SAVEPOINT conflicting_customer")

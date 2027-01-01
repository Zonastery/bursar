"""Execute the Python billing-onboarding contract without network or database I/O."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from typing import cast
from unittest.mock import MagicMock

import stripe
from paddle_billing import Client, Environment, Options

from bursar import (
    BillingEventType,
    BillingStore,
    Bursar,
    CommerceOptions,
    CreateCheckoutInput,
    CreditStore,
    PricingEngine,
    ReserveOptions,
    UsageMetrics,
)
from bursar.providers import PaddleProvider, StripeProvider


async def main() -> None:
    engine = PricingEngine.from_dict(
        {
            "version": 1,
            "credits": {},
            "pricing": {
                "operations": {
                    "export_report": {"charge": {"type": "flat", "amount": "2"}}
                }
            },
        }
    )
    cost = engine.calculate(
        UsageMetrics(operation="export_report", measures={"observed": 1})
    )
    assert cost.total == 2
    assert cost.breakdown["measures"]["observed"] == "1"
    assert ReserveOptions(idempotency_key="job:docs", operation_type="export_report")

    webhook_secret = "whsec_docs_smoke"
    stripe_client = stripe.StripeClient("sk_test_docs_smoke")
    bursar = Bursar(
        credit_store=cast(CreditStore, object()),
        billing_store=cast(BillingStore, MagicMock(spec=BillingStore)),
        commerce_options=CommerceOptions(
            tenant_id="018f7f5f-7b4a-7000-8000-000000000001",
            provider_environment="test",
            default_provider="stripe",
            providers={
                "paddle": lambda context: PaddleProvider(
                    get_client=lambda: Client("test", options=Options(environment=Environment.SANDBOX)),
                    webhook_secret=webhook_secret,
                    event_sink=context.event_sink,
                ),
                "stripe": lambda context: StripeProvider(
                    get_client=lambda: stripe_client,
                    webhook_secret=webhook_secret,
                    event_sink=context.event_sink,
                ),
            },
        ),
    )

    checkout = CreateCheckoutInput(
        subject_id="actor_docs_smoke",
        account_id="account_docs_smoke",
        offer_key="pro_monthly",
        return_url="https://app.example.com/billing/success",
        cancel_url="https://app.example.com/billing",
        operation_key="checkout:docs-smoke",
    )
    assert checkout.account_id == "account_docs_smoke"

    raw_body = json.dumps(
        {
            "id": "evt_docs_smoke",
            "object": "event",
            "created": int(time.time()),
            "data": {"object": {"id": "pi_docs_smoke", "metadata": {}}},
            "livemode": False,
            "pending_webhooks": 1,
            "request": None,
            "type": "payment_intent.succeeded",
        },
        separators=(",", ":"),
    )
    timestamp = int(time.time())
    signature = hmac.new(
        webhook_secret.encode(),
        f"{timestamp}.{raw_body}".encode(),
        hashlib.sha256,
    ).hexdigest()
    result = await bursar.require_commerce().handle_webhook(
        provider="stripe",
        raw_body=raw_body,
        headers={"stripe-signature": f"t={timestamp},v1={signature}"},
    )
    assert result.provider == "stripe"
    assert result.received is True
    assert result.retryable is False
    assert result.event_id == "evt_docs_smoke"
    assert result.event_type == "payment_intent.succeeded"
    # Verify an unrelated event without writing to the ledger.
    paddle_body = json.dumps(
        {
            "event_id": "evt_01hv8x2acma2gz7he8kg2s0hna",
            "event_type": "product.updated",
            "occurred_at": "2026-01-01T00:00:00Z",
            "data": {},
        }
    )
    timestamp = int(time.time())
    digest = hmac.digest(
        webhook_secret.encode(), f"{timestamp}:{paddle_body}".encode(), "sha256"
    ).hex()
    verified = await bursar.require_commerce().handle_webhook(
        provider="paddle",
        raw_body=paddle_body,
        headers={"Paddle-Signature": f"ts={timestamp};h1={digest}"},
    )
    assert verified.provider == "paddle" and verified.received
    assert verified.event_type == "product.updated"
    assert BillingEventType.subscription_created.value == "subscription.created"
    assert BillingEventType.subscription_renewed.value == "subscription.renewed"


if __name__ == "__main__":
    asyncio.run(main())

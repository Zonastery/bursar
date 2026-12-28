import { beforeEach, describe, expect, it, vi } from "vitest";

import type { BillingEventSink } from "../src/billing/contracts.js";
import { assertBillingEvent } from "../src/billing/types/index.js";
import { StoreUnavailableError } from "../src/errors.js";
import type { WebhookRequest } from "../src/providers/types.js";
import type { JsonObject } from "../src/shared/json.js";
import {
  makePaddleProvider,
  paddleCycle,
  paddlePeriod,
  paddlePrice,
  paddleSubscription,
  paddleTopup,
  signedPaddleWebhook,
} from "./helpers/paddle-fixtures.js";

const ingestBillingEvent = vi
  .fn<BillingEventSink["ingestBillingEvent"]>()
  .mockResolvedValue({ handled: true });
const provider = makePaddleProvider({ ingestBillingEvent });
const { data } = paddleTopup;

async function deliver(eventType: string, payload: JsonObject) {
  const request = signedPaddleWebhook({ ...paddleTopup, event_type: eventType, data: payload });
  const result = await provider.handleWebhook(request);
  expect(result).toEqual({
    received: true,
    retryable: false,
    provider: "paddle",
    eventId: paddleTopup.event_id,
    eventType,
  });
}

function recordedEvent() {
  const event = ingestBillingEvent.mock.calls[0]?.[0];
  if (!event) throw new Error("Expected a billing event");
  assertBillingEvent(event);
  return event;
}

describe("verified Paddle notifications", () => {
  beforeEach(() => ingestBillingEvent.mockClear());

  it("verifies the raw cross-SDK fixture and ingests a pre-tax payment with the event ID", async () => {
    const request = signedPaddleWebhook(paddleTopup);
    const result = await provider.handleWebhook({
      ...request,
      headers: { "paddle-signature": request.headers["Paddle-Signature"] },
    });
    expect(result.received).toBe(true);
    expect(recordedEvent()).toEqual({
      eventId: paddleTopup.event_id,
      occurredAt: paddleTopup.occurred_at,
      provider: "paddle",
      eventType: "payment.succeeded",
      accountId: data.custom_data.bursar_account_id,
      customer: { providerCustomerId: data.customer_id },
      metadata: { ...data.custom_data, paddle_transaction_id: data.id },
      payment: {
        providerPaymentId: data.id,
        currency: "USD",
        amountMinor: 1000,
        taxMinor: 200,
        status: "succeeded",
        purpose: "credit_topup",
        refs: { priceId: paddlePrice.id },
      },
    });
  });

  it("verifies any matching h1 during Paddle signing key rotation", async () => {
    const request = signedPaddleWebhook(paddleTopup);
    const signature = request.headers["Paddle-Signature"];
    const other = `h1=${"a".repeat(64)}`;
    for (const header of [`${signature};${other}`, signature.replace(";h1=", `;${other};h1=`)]) {
      const result = await provider.handleWebhook({
        ...request,
        headers: { "paddle-signature": header },
      });
      expect(result.received).toBe(true);
    }
    expect(ingestBillingEvent).toHaveBeenCalledTimes(2);
  });

  it("fails closed on missing, stale, duplicate, malformed and tampered signatures", async () => {
    const request = signedPaddleWebhook(paddleTopup);
    const signature = request.headers["Paddle-Signature"];
    const requests: WebhookRequest[] = [
      { ...request, headers: {} },
      { ...request, headers: { "paddle-signature": "malformed" } },
      { ...request, headers: { "paddle-signature": `ts=1;${signature}` } },
      { ...request, headers: { "paddle-signature": signature.replace(";", "abc;") } },
      { ...request, headers: { "paddle-signature": `${signature};h1=bad` } },
      { ...request, headers: { ...request.headers, "paddle-signature": "duplicate" } },
      { ...request, rawBody: JSON.stringify(paddleTopup) },
      signedPaddleWebhook(paddleTopup, Math.floor(Date.now() / 1000) - 30),
      signedPaddleWebhook(paddleTopup, Math.floor(Date.now() / 1000) + 30),
    ];
    for (const invalid of requests) {
      await expect(provider.handleWebhook(invalid)).resolves.toEqual({
        provider: "paddle",
        received: false,
        retryable: false,
        eventId: null,
        eventType: null,
      });
    }
    expect(ingestBillingEvent).not.toHaveBeenCalled();
  });

  it("does not trust client-created checkout references or premature payment events", async () => {
    await deliver("transaction.completed", { ...data, origin: "web" });
    await deliver("transaction.paid", data);
    await deliver("adjustment.updated", { action: "credit" });
    await deliver("customer.created", { ...data.custom_data });
    await deliver("transaction.canceled", { origin: "subscription_update" });
    expect(ingestBillingEvent).not.toHaveBeenCalled();
  });

  it("protects the real transaction identity and omits unrelated automatic payment attempts", async () => {
    await deliver("transaction.canceled", {
      ...data,
      custom_data: {
        ...data.custom_data,
        paddle_transaction_id: "txn_false",
        auto_recharge_attempt_id: "fake",
      },
    });
    const event = recordedEvent();
    expect(event.eventType).toBe("checkout.expired");
    expect(event.metadata).toEqual({ ...data.custom_data, paddle_transaction_id: data.id });
  });

  it("retains subscription purpose on an initial failed payment without a subscription ID", async () => {
    await deliver("transaction.payment_failed", {
      ...data,
      status: "ready",
      items: [{ price: { ...paddlePrice, billing_cycle: paddleCycle } }],
    });
    expect(recordedEvent()).toMatchObject({
      eventType: "payment.failed",
      payment: { status: "failed", purpose: "subscription" },
    });
  });

  it.each([
    "subscription_charge",
    "subscription_update",
    "subscription_payment_method_change",
    "subscription_recurring",
  ])("records %s without trusting copied checkout data", async (origin) => {
    const cycle = origin === "subscription_recurring";
    await deliver("transaction.completed", {
      ...data,
      origin,
      subscription_id: paddleSubscription.id,
      items: cycle ? data.items : [...data.items, ...data.items],
      billing_period: paddlePeriod,
    });
    const event = recordedEvent();
    expect(event.metadata).toBeUndefined();
    expect(event.accountId).toBeUndefined();
    expect(event.subscription).toEqual({
      providerSubscriptionId: paddleSubscription.id,
      cyclePayment: cycle,
      refs: cycle ? { priceId: paddlePrice.id } : null,
      periodStart: cycle ? paddlePeriod.starts_at : null,
      periodEnd: cycle ? paddlePeriod.ends_at : null,
    });
  });

  it("does not grant a cycle from a zero-value trial", async () => {
    await deliver("transaction.completed", {
      ...data,
      subscription_id: paddleSubscription.id,
      details: { totals: { total: "0", tax: "0" } },
    });
    expect(recordedEvent().subscription?.cyclePayment).toBe(false);
  });

  it.each([
    ["subscription.created", "trialing", "subscription.created"],
    ["subscription.activated", "active", "subscription.activated"],
    ["subscription.past_due", "past_due", "subscription.updated"],
    ["subscription.trialing", "trialing", "subscription.updated"],
    ["subscription.updated", "active", "subscription.updated"],
    ["subscription.canceled", "canceled", "subscription.canceled"],
    ["subscription.paused", "paused", "subscription.paused"],
    ["subscription.resumed", "active", "subscription.resumed"],
  ])(
    "maps %s to the lifecycle with trusted identity only on creation",
    async (type, status, expected) => {
      const cancel = type === "subscription.updated";
      await deliver(type, {
        ...paddleSubscription,
        status,
        scheduled_change: cancel ? { action: "cancel", effective_at: paddlePeriod.ends_at } : null,
      });
      const event = recordedEvent();
      expect(event.eventType).toBe(expected);
      expect(event.accountId).toEqual(
        type === "subscription.created" ? data.custom_data.bursar_account_id : undefined,
      );
      expect(event.subscription).toMatchObject({
        providerSubscriptionId: paddleSubscription.id,
        status,
        cancelAtPeriodEnd: cancel,
        cancelAt: cancel ? paddlePeriod.ends_at : null,
        periodStart: paddlePeriod.starts_at,
        periodEnd: paddlePeriod.ends_at,
        interval: "month",
        intervalCount: 1,
        trialEnd: status === "trialing" ? paddlePeriod.ends_at : null,
        refs: { priceId: "pri_monthly" },
      });
    },
  );

  it.each([
    ["pending_approval", "adjustment.created", "refund.created", "pending"],
    ["approved", "adjustment.updated", "refund.updated", "succeeded"],
    ["rejected", "adjustment.updated", "refund.failed", "failed"],
  ])("records %s refunds", async (state, type, expected, status) => {
    await deliver(type, {
      id: "adj_1",
      transaction_id: data.id,
      action: "refund",
      status: state,
      currency_code: "USD",
      totals: { total: "1200" },
    });
    expect(recordedEvent()).toMatchObject({
      eventType: expected,
      refund: { providerRefundId: "adj_1", providerPaymentId: data.id, amountMinor: 1200, status },
    });
  });

  it.each([
    ["chargeback_warning", "needs_response"],
    ["chargeback", "lost"],
    ["chargeback_reverse", "won"],
    ["chargeback_warning_reverse", "won"],
  ])("correlates %s with the transaction", async (action, status) => {
    await deliver("adjustment.created", {
      id: "adj_2",
      transaction_id: data.id,
      action,
      status: "approved",
    });
    expect(recordedEvent().dispute).toMatchObject({
      providerDisputeId: data.id,
      providerPaymentId: data.id,
      status,
    });
  });

  it("rejects malformed signed financial events before calling the sink", async () => {
    const mutations: JsonObject[] = [
      { status: "paid" },
      { items: [] },
      { items: [...data.items, ...data.items] },
      { origin: "subscription_recurring" },
      { custom_data: { bursar_account_id: true } },
      { details: { totals: { total: "9007199254740992", tax: "0" } } },
      { details: { totals: { total: "10.00", tax: "0" } } },
      { details: { totals: { total: "1", tax: "2" } } },
      { details: { totals: { total: "1", tax: "0", currency_code: "EUR" } } },
    ];
    for (const invalid of mutations) {
      await expect(deliver("transaction.completed", { ...data, ...invalid })).rejects.toThrow();
    }
    expect(ingestBillingEvent).not.toHaveBeenCalled();
  });

  it("leaves an out-of-order receipt retryable", async () => {
    ingestBillingEvent.mockResolvedValueOnce({
      handled: false,
      error: "subscription_lifecycle_pending",
    });
    await expect(deliver("transaction.completed", data)).rejects.toBeInstanceOf(
      StoreUnavailableError,
    );
  });
});

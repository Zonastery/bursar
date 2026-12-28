import { z } from "zod";

import type { BillingEventSink } from "../../billing/contracts.js";
import type { BillingEvent } from "../../billing/types/index.js";
import type { JsonObject } from "../../shared/json.js";
import { callBillingEventSink, requireCurrency, requireMinorUnits } from "../_shared.js";
import type { WebhookResult } from "../types.js";

const subscriptionEvents = new Map<string, BillingEvent["eventType"]>([
  ["subscription.created", "subscription.created"],
  ["subscription.activated", "subscription.activated"],
  ["subscription.trialing", "subscription.updated"],
  ["subscription.updated", "subscription.updated"],
  ["subscription.past_due", "subscription.updated"],
  ["subscription.paused", "subscription.paused"],
  ["subscription.resumed", "subscription.resumed"],
  ["subscription.canceled", "subscription.canceled"],
]);

const identifier = z.string().trim().min(1);
const instant = z.iso.datetime({ offset: true });
const period = z.object({ starts_at: instant, ends_at: instant });
const cycle = z.object({
  interval: z.enum(["day", "week", "month", "year"]),
  frequency: z.int().positive(),
});
const singlePrice = z.tuple([
  z.object({
    price: z.object({ id: identifier, billing_cycle: cycle.nullish() }),
  }),
]);
const envelope = z.object({
  event_id: identifier,
  event_type: identifier,
  occurred_at: instant,
  data: z.record(z.string(), z.json()),
});
const subscription = z.object({
  id: identifier,
  status: z.enum(["active", "trialing", "past_due", "paused", "canceled"]),
  items: singlePrice,
  billing_cycle: cycle,
  current_billing_period: period.nullish(),
  scheduled_change: z.object({ action: identifier, effective_at: instant }).nullish(),
  canceled_at: instant.nullish(),
});
const transaction = z.object({
  id: identifier,
  status: identifier,
  currency_code: identifier,
  subscription_id: identifier.nullish(),
  billing_period: period.nullish(),
  details: z.object({
    totals: z.object({ total: z.string(), tax: z.string(), currency_code: identifier.optional() }),
  }),
});
const refund = z.object({
  id: identifier,
  status: z.enum(["pending_approval", "approved", "rejected"]),
  totals: z.object({ total: z.string() }),
  currency_code: identifier,
});

type EventDetails = Omit<BillingEvent, "provider" | "eventId" | "occurredAt">;

// Only originating transactions carry checkout identity. Paddle copies custom_data
// to later transactions, and a browser-created checkout can supply arbitrary data.
function checkoutIdentity(data: JsonObject, transactionId: string) {
  const custom = z.record(z.string(), z.json()).parse(data.custom_data);
  const accountId = identifier.parse(custom.bursar_account_id);
  const metadata: JsonObject = {
    bursar_account_id: accountId,
    checkout_intent_id: identifier.parse(custom.checkout_intent_id),
    paddle_transaction_id: transactionId,
  };
  for (const [key, value] of Object.entries(custom)) {
    if (key === "auto_recharge_attempt_id" || key === "__proto__" || Object.hasOwn(metadata, key))
      continue;
    const parsed = z.string().safeParse(value);
    if (parsed.success) metadata[key] = parsed.data;
  }
  return { accountId, metadata };
}

function mapSubscription(data: JsonObject, eventType: BillingEvent["eventType"]): EventDetails {
  const value = subscription.parse(data);
  const current = value.current_billing_period;
  const cancel = value.scheduled_change?.action === "cancel";
  const event: EventDetails = {
    eventType,
    subscription: {
      providerSubscriptionId: value.id,
      status: value.status,
      refs: { priceId: value.items[0].price.id },
      interval: value.billing_cycle.interval,
      intervalCount: value.billing_cycle.frequency,
      periodStart: current?.starts_at ?? null,
      periodEnd: current?.ends_at ?? null,
      trialEnd: value.status === "trialing" ? (current?.ends_at ?? null) : null,
      cancelAtPeriodEnd: cancel,
      cancelAt: cancel ? (value.scheduled_change?.effective_at ?? null) : null,
      endedAt: value.canceled_at ?? null,
    },
  };
  if (eventType === "subscription.created") {
    return { ...event, ...checkoutIdentity(data, identifier.parse(data.transaction_id)) };
  }
  return event;
}

const subscriptionOrigins = new Set([
  "subscription_recurring",
  "subscription_update",
  "subscription_charge",
  "subscription_payment_method_change",
]);

function mapTransaction(data: JsonObject, eventType: string): EventDetails | undefined {
  const origin = identifier.parse(data.origin);
  const initial = origin === "api";
  if (!initial && !subscriptionOrigins.has(origin)) return;
  if (eventType === "transaction.canceled") {
    if (!initial) return;
    return { eventType: "checkout.expired", ...checkoutIdentity(data, identifier.parse(data.id)) };
  }
  const value = transaction.parse(data);
  const succeeded = eventType === "transaction.completed";
  if (succeeded && value.status !== "completed")
    throw new TypeError("Paddle transaction.completed requires completed status");
  // Plan changes may contain both credits and charges. Record those receipts
  // without inferring a cycle or replacing the subscription price from them.
  const regular = initial || origin === "subscription_recurring";
  const price = regular ? singlePrice.parse(data.items)[0].price : null;
  const refs = price ? { priceId: price.id } : null;
  const recurring = !initial || Boolean(price?.billing_cycle);
  if (!value.subscription_id && (!initial || (succeeded && recurring))) {
    throw new TypeError("Paddle subscription payment requires a subscription ID");
  }
  const totals = value.details.totals;
  const total = requireMinorUnits(totals.total, "Paddle totals.total");
  const tax = requireMinorUnits(totals.tax, "Paddle totals.tax");
  const currency = requireCurrency(value.currency_code, "Paddle currency_code");
  if (tax > total || (totals.currency_code && totals.currency_code !== currency))
    throw new TypeError("Inconsistent Paddle transaction totals");

  const event: EventDetails = {
    eventType: succeeded ? "payment.succeeded" : "payment.failed",
    payment: {
      providerPaymentId: value.id,
      amountMinor: total - tax,
      taxMinor: tax,
      currency,
      purpose: value.subscription_id || recurring ? "subscription" : "credit_topup",
      status: succeeded ? "succeeded" : "failed",
      refs,
    },
  };
  if (value.subscription_id) {
    const cyclePayment = regular && total > 0;
    const current = cyclePayment ? value.billing_period : null;
    event.subscription = {
      providerSubscriptionId: value.subscription_id,
      cyclePayment,
      refs,
      periodStart: current?.starts_at ?? null,
      periodEnd: current?.ends_at ?? null,
    };
  }
  return initial ? { ...event, ...checkoutIdentity(data, value.id) } : event;
}

const disputeActions = new Set([
  "chargeback",
  "chargeback_warning",
  "chargeback_reverse",
  "chargeback_warning_reverse",
]);

function mapAdjustment(data: JsonObject, eventType: string): EventDetails | undefined {
  const action = identifier.parse(data.action);
  if (action !== "refund" && !disputeActions.has(action)) return;
  const providerPaymentId = identifier.parse(data.transaction_id);
  const reason = identifier.nullish().parse(data.reason) ?? null;
  if (action === "refund") {
    const value = refund.parse(data);
    return {
      eventType:
        value.status === "rejected"
          ? "refund.failed"
          : eventType === "adjustment.created"
            ? "refund.created"
            : "refund.updated",
      refund: {
        providerRefundId: value.id,
        providerPaymentId,
        amountMinor: requireMinorUnits(value.totals.total, "Paddle refund total", true),
        currency: requireCurrency(value.currency_code, "Paddle refund currency"),
        status:
          value.status === "approved"
            ? "succeeded"
            : value.status === "rejected"
              ? "failed"
              : "pending",
        reason,
      },
    };
  }
  const reversed = identifier.parse(data.status) === "reversed" || action.endsWith("_reverse");
  const warning = action === "chargeback_warning" && !reversed;
  return {
    eventType: warning ? "dispute.created" : "dispute.closed",
    dispute: {
      // A reversal is a separate adjustment on the same transaction.
      providerDisputeId: providerPaymentId,
      providerPaymentId,
      status: reversed ? "won" : warning ? "needs_response" : "lost",
      reason,
    },
  };
}

function mapEvent(type: string, data: JsonObject): EventDetails | undefined {
  const lifecycle = subscriptionEvents.get(type);
  if (lifecycle) return mapSubscription(data, lifecycle);
  switch (type) {
    case "transaction.completed":
    case "transaction.payment_failed":
    case "transaction.canceled":
      return mapTransaction(data, type);
    case "adjustment.created":
    case "adjustment.updated":
      return mapAdjustment(data, type);
  }
}

/** Called only after the SDK verifies the original, unmodified request body. */
export async function handlePaddleWebhook(
  rawBody: string,
  sink: BillingEventSink,
): Promise<WebhookResult> {
  const {
    event_type: eventType,
    event_id: eventId,
    occurred_at: occurredAt,
    data,
  } = envelope.parse(JSON.parse(rawBody));
  const details = mapEvent(eventType, data);
  if (details) {
    const providerCustomerId = identifier.nullish().parse(data.customer_id);
    if (providerCustomerId) details.customer = { providerCustomerId };
    await callBillingEventSink(sink, { provider: "paddle", eventId, occurredAt, ...details });
  }
  return { received: true, retryable: false, provider: "paddle", eventId, eventType };
}

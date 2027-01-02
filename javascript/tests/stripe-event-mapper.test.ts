import { describe, expect, it, vi } from "vitest";
import type Stripe from "stripe";
import type { BillingEventSink } from "../src/billing/contracts.js";
import type { BillingEvent } from "../src/billing/types/index.js";
import { handleStripeWebhook } from "../src/providers/stripe/event-mapper.js";
import type { JsonObject } from "../src/shared/json.js";

interface StripeClientFixture {
  checkout: {
    sessions: {
      retrieve: (id: string) => Promise<JsonObject>;
    };
  };
  subscriptions: {
    retrieve: (id: string) => Promise<JsonObject>;
  };
}

function testStripe<TStripe>(stripe: TStripe): Stripe {
  // SAFETY: The mapper only calls checkout.sessions.retrieve and subscriptions.retrieve.
  return stripe as Stripe;
}

function testStripeEvent<TEvent>(event: TEvent): Stripe.Event {
  // SAFETY: The mapper tests provide the fields consumed by each event branch.
  return event as Stripe.Event;
}

function subscriptionFixture() {
  return {
    id: "sub_1",
    customer: "cus_1",
    status: "active",
    cancel_at_period_end: false,
    metadata: { bursar_account_id: "u1" },
    trial_end: null,
    cancel_at: null,
    ended_at: null,
    items: {
      data: [
        {
          id: "si_1",
          current_period_start: 1_764_547_200,
          current_period_end: 1_767_225_600,
          price: { id: "price_pro", product: "prod_pro" },
        },
      ],
    },
  };
}

function fakeStripe(options?: {
  checkoutRetrieve?: (id: string) => Promise<JsonObject>;
  subscriptionRetrieve?: (id: string) => Promise<JsonObject>;
}): Stripe {
  const fixture: StripeClientFixture = {
    checkout: {
      sessions: {
        retrieve:
          options?.checkoutRetrieve ??
          (async () => ({
            line_items: {
              data: [{ price: { id: "price_topup", product: "prod_topup" } }],
            },
          })),
      },
    },
    subscriptions: {
      retrieve: options?.subscriptionRetrieve ?? (async () => subscriptionFixture()),
    },
  };
  return testStripe(fixture);
}

function sink(): BillingEventSink & { events: BillingEvent[] } {
  const events: BillingEvent[] = [];
  return {
    events,
    ingestBillingEvent: async (billingEvent: BillingEvent) => {
      events.push(billingEvent);
      return { handled: true };
    },
  };
}

function event(type: string, object: JsonObject): Stripe.Event {
  const fixture = {
    id: `evt_${type}`,
    type,
    created: 1_767_225_600,
    data: { object },
  };
  return testStripeEvent(fixture);
}

describe("Stripe webhook mapper", () => {
  it.each([
    [undefined, undefined],
    ["subscription_create", true],
    ["subscription_cycle", true],
    ["subscription_update", false],
    ["subscription_threshold", false],
    ["manual", false],
    [null, false],
    ["future_reason", false],
  ])("classifies invoice billing reason %s", async (reason, expected) => {
    const target = sink();
    const invoice: JsonObject = {
      id: "in_classify",
      customer: "cus_1",
      amount_paid: 1000,
      amount_due: 1000,
      currency: "usd",
      parent: { type: "subscription_details", subscription_details: { subscription: "sub_1" } },
    };
    if (reason !== undefined) invoice.billing_reason = reason;
    await handleStripeWebhook(event("invoice.paid", invoice), target, fakeStripe());
    expect(target.events[0]?.subscription?.cyclePayment).toBe(expected);
    if (reason === undefined)
      expect(target.events[0]?.subscription).not.toHaveProperty("cyclePayment");
  });

  it("maps the official subscription lifecycle event set", async () => {
    const target = sink();
    const stripe = fakeStripe();
    const lifecycle = [
      ["customer.subscription.created", "subscription.created", "active"],
      ["customer.subscription.paused", "subscription.paused", "paused"],
      ["customer.subscription.resumed", "subscription.resumed", "active"],
      ["customer.subscription.trial_will_end", "subscription.trial_will_end", "trialing"],
    ] as const;

    for (const [providerEvent, billingEvent, status] of lifecycle) {
      await handleStripeWebhook(
        event(providerEvent, { ...subscriptionFixture(), status }),
        target,
        stripe,
      );
      expect(target.events.at(-1)).toMatchObject({
        eventType: billingEvent,
        accountId: "u1",
        customer: { providerCustomerId: "cus_1" },
        subscription: {
          providerSubscriptionId: "sub_1",
          status,
          refs: { priceId: "price_pro", productId: "prod_pro" },
        },
      });
    }
  });

  it.each([
    ["customer.subscription.updated", "active", "subscription.cancellation_scheduled"],
    ["customer.subscription.updated", "canceled", "subscription.canceled"],
    ["customer.subscription.deleted", "active", "subscription.canceled"],
  ])("maps %s with %s status to %s", async (type, status, expected) => {
    const target = sink();
    const subscription = { ...subscriptionFixture(), status, cancel_at_period_end: true };
    await handleStripeWebhook(event(type, subscription), target, fakeStripe());
    const mapped = target.events[0];
    expect(mapped?.eventType).toBe(expected);
    if (type === "customer.subscription.deleted") {
      expect(mapped?.subscription?.status).toBe("canceled");
      expect(mapped?.subscription?.endedAt).toBe(mapped?.occurredAt);
    }
  });

  it("maps current subscription periods and invoice parent references", async () => {
    const target = sink();
    const subscription = subscriptionFixture();
    const stripe = fakeStripe({
      subscriptionRetrieve: async () => ({
        ...subscription,
        metadata: { ...subscription.metadata, checkout_intent_id: "intent-from-subscription" },
      }),
    });

    await handleStripeWebhook(event("customer.subscription.updated", subscription), target, stripe);
    await handleStripeWebhook(
      event("customer.subscription.deleted", {
        ...subscription,
        status: "canceled",
        ended_at: 1_767_225_600,
      }),
      target,
      stripe,
    );
    await handleStripeWebhook(
      event("invoice.paid", {
        id: "in_1",
        parent: {
          type: "subscription_details",
          subscription_details: {
            subscription: "sub_1",
            metadata: { bursar_account_id: "u1", source: "subscription" },
          },
        },
        customer: "cus_1",
        metadata: { invoice_key: "invoice_value" },
        amount_paid: 1000,
        amount_due: 1000,
        currency: "usd",
        period_start: 1_764_547_200,
        period_end: 1_767_225_600,
      }),
      target,
      stripe,
    );

    expect(target.events.map((item) => item.eventType)).toEqual([
      "subscription.updated",
      "subscription.canceled",
      "invoice.paid",
    ]);
    expect(target.events[0]?.subscription).toMatchObject({
      periodStart: new Date(1_764_547_200 * 1000).toISOString(),
      periodEnd: new Date(1_767_225_600 * 1000).toISOString(),
      refs: { priceId: "price_pro", productId: "prod_pro" },
    });
    expect(target.events[2]).toMatchObject({
      accountId: "u1",
      metadata: {
        bursar_account_id: "u1",
        source: "subscription",
        invoice_key: "invoice_value",
        checkout_intent_id: "intent-from-subscription",
      },
      invoice: { providerInvoiceId: "in_1", currency: "USD" },
    });
  });

  it("waits for delayed checkout payment events and separates tax from subtotal", async () => {
    const target = sink();
    const checkoutRetrieve = vi.fn(async () => ({
      line_items: {
        data: [{ price: { id: "price_topup", product: "prod_topup" } }],
      },
    }));
    const stripe = fakeStripe({ checkoutRetrieve });
    const session = {
      id: "cs_1",
      client_reference_id: "u1",
      mode: "payment",
      customer: "cus_1",
      customer_details: { email: "u1@example.com" },
      payment_intent: "pi_1",
      amount_subtotal: 1000,
      amount_total: 1180,
      total_details: { amount_tax: 180 },
      currency: "usd",
      metadata: { checkout_intent_id: "intent_1" },
    };

    await handleStripeWebhook(
      event("checkout.session.completed", { ...session, payment_status: "unpaid" }),
      target,
      stripe,
    );
    expect(target.events).toEqual([]);
    expect(checkoutRetrieve).not.toHaveBeenCalled();

    await handleStripeWebhook(
      event("checkout.session.async_payment_succeeded", {
        ...session,
        payment_status: "paid",
      }),
      target,
      stripe,
    );
    expect(target.events[0]).toMatchObject({
      eventType: "payment.succeeded",
      accountId: "u1",
      customer: { providerCustomerId: "cus_1", email: "u1@example.com" },
      metadata: { checkout_intent_id: "intent_1" },
      payment: {
        providerPaymentId: "pi_1",
        amountMinor: 1000,
        taxMinor: 180,
        currency: "USD",
        status: "succeeded",
        refs: { priceId: "price_topup", productId: "prod_topup" },
      },
    });

    await handleStripeWebhook(
      event("checkout.session.async_payment_failed", {
        ...session,
        id: "cs_2",
        payment_intent: "pi_2",
        payment_status: "unpaid",
      }),
      target,
      stripe,
    );
    expect(target.events[1]).toMatchObject({
      eventType: "payment.failed",
      payment: { providerPaymentId: "pi_2", status: "failed" },
    });
  });

  it.each([
    [{}, {}, /mode/],
    [{ mode: "unknown" }, {}, /mode/],
    [{ mode: "subscription" }, {}, /subscription ID/],
    [{ mode: "subscription", subscription: "   " }, {}, /subscription ID/],
    [{ mode: "subscription", subscription: "sub_1" }, {}, /payment status/],
    [{ mode: "payment", payment_status: "unpaid" }, {}, /payment status/],
    [{ mode: "payment", payment_status: "no_payment_required" }, {}, /payment status/],
    [{ mode: "payment" }, {}, /payment status/],
    [{ mode: "payment", payment_status: "paid" }, { amount_discount: 1 }, /discounts/],
  ])("rejects ambiguous successful checkout evidence", async (fields, lineFields, error) => {
    const target = sink();
    const stripe = fakeStripe({
      checkoutRetrieve: async () => ({
        line_items: { data: [{ ...lineFields, price: { id: "price_1" } }] },
      }),
    });
    await expect(
      handleStripeWebhook(
        event("checkout.session.async_payment_succeeded", {
          id: "cs_bad",
          amount_total: 100,
          currency: "usd",
          ...fields,
        }),
        target,
        stripe,
      ),
    ).rejects.toThrow(error);
    expect(target.events).toHaveLength(0);
  });

  it("ignores setup checkouts without retrieving them", async () => {
    const target = sink();
    const checkoutRetrieve = vi.fn();
    await handleStripeWebhook(
      event("checkout.session.completed", { id: "cs_setup", mode: "setup" }),
      target,
      fakeStripe({ checkoutRetrieve }),
    );
    expect(target.events).toHaveLength(0);
    expect(checkoutRetrieve).not.toHaveBeenCalled();
  });

  it("ignores setup expiration and maps trial subscriptions without fetching lines", async () => {
    const target = sink();
    const checkoutRetrieve = vi.fn();
    const stripe = fakeStripe({ checkoutRetrieve });
    await handleStripeWebhook(
      event("checkout.session.expired", { id: "cs_setup", mode: "setup" }),
      target,
      stripe,
    );
    await handleStripeWebhook(
      event("checkout.session.completed", {
        id: "cs_trial",
        mode: "subscription",
        subscription: "sub_1",
        payment_status: "no_payment_required",
      }),
      target,
      stripe,
    );
    for (const mode of ["payment", "subscription"]) {
      await handleStripeWebhook(
        event("checkout.session.expired", { id: `cs_${mode}`, mode }),
        target,
        stripe,
      );
    }
    expect(target.events.map((item) => item.eventType)).toEqual([
      "checkout.completed",
      "checkout.expired",
      "checkout.expired",
    ]);
    expect(checkoutRetrieve).not.toHaveBeenCalled();
  });

  it("records the charged amount excluding tax", async () => {
    const target = sink();
    await handleStripeWebhook(
      event("checkout.session.async_payment_succeeded", {
        id: "cs_discount",
        mode: "payment",
        payment_status: "paid",
        payment_intent: "pi_discount",
        amount_subtotal: 1000,
        amount_total: 660,
        total_details: { amount_tax: 60 },
        currency: "usd",
      }),
      target,
      fakeStripe(),
    );
    expect(target.events[0]?.payment).toMatchObject({ amountMinor: 600, taxMinor: 60 });
  });

  it("rejects discounted top-ups before sending them to billing", async () => {
    const target = sink();
    await expect(
      handleStripeWebhook(
        event("checkout.session.async_payment_succeeded", {
          id: "cs_discount",
          mode: "payment",
          payment_status: "paid",
          amount_total: 500,
          total_details: { amount_tax: 0, amount_discount: 500 },
          currency: "usd",
        }),
        target,
        fakeStripe(),
      ),
    ).rejects.toThrow(/discounts are not supported/);
    expect(target.events).toHaveLength(0);
  });

  it("rejects a successful top-up without an expanded price", async () => {
    const target = sink();
    const stripe = fakeStripe({ checkoutRetrieve: async () => ({ line_items: { data: [] } }) });
    await expect(
      handleStripeWebhook(
        event("checkout.session.async_payment_succeeded", {
          id: "cs_missing",
          mode: "payment",
          payment_status: "paid",
          amount_total: 100,
          currency: "usd",
        }),
        target,
        stripe,
      ),
    ).rejects.toThrow(/expanded line item/);
    expect(target.events).toHaveLength(0);
  });

  it("accepts discounts on failed subscription checkouts", async () => {
    const target = sink();
    await handleStripeWebhook(
      event("checkout.session.async_payment_failed", {
        id: "cs_failed",
        mode: "subscription",
        amount_total: 100,
        currency: "usd",
        total_details: { amount_discount: 10 },
      }),
      target,
      fakeStripe(),
    );
    expect(target.events[0]?.eventType).toBe("payment.failed");
  });

  it.each([
    [{ data: [{ price: { id: "a" } }, { price: { id: "b" } }] }, 0],
    [{ data: [{ price: { id: "a" } }], has_more: true }, 0],
    [{ data: [{ price: { id: "a" } }], has_more: false }, 100],
  ])("rejects ambiguous checkout lines and shipping", async (lineItems, shipping) => {
    const target = sink();
    const stripe = fakeStripe({ checkoutRetrieve: vi.fn(async () => ({ line_items: lineItems })) });
    await expect(
      handleStripeWebhook(
        event("checkout.session.async_payment_succeeded", {
          id: "cs_ambiguous",
          mode: "payment",
          payment_status: "paid",
          payment_intent: "pi_1",
          amount_total: 1100,
          total_details: { amount_tax: 0, amount_shipping: shipping },
          currency: "usd",
        }),
        target,
        stripe,
      ),
    ).rejects.toThrow(/line item|shipping/);
    expect(target.events).toHaveLength(0);
  });

  it("maps subscription checkout and expiration with current object shapes", async () => {
    const target = sink();
    const stripe = fakeStripe();

    await handleStripeWebhook(
      event("checkout.session.completed", {
        id: "cs_sub",
        client_reference_id: "u1",
        mode: "subscription",
        payment_status: "paid",
        subscription: "sub_1",
        customer: "cus_1",
        metadata: { plan_slug: "pro", checkout_intent_id: "intent_sub" },
      }),
      target,
      stripe,
    );
    await handleStripeWebhook(
      event("checkout.session.expired", {
        id: "cs_expired",
        client_reference_id: "u1",
        customer: "cus_1",
        metadata: { checkout_intent_id: "intent_expired" },
      }),
      target,
      stripe,
    );

    expect(target.events[0]).toMatchObject({
      eventType: "checkout.completed",
      metadata: { plan_slug: "pro", checkout_intent_id: "intent_sub" },
      subscription: {
        providerSubscriptionId: "sub_1",
        periodStart: new Date(1_764_547_200 * 1000).toISOString(),
        periodEnd: new Date(1_767_225_600 * 1000).toISOString(),
        refs: { priceId: "price_pro", productId: "prod_pro" },
      },
    });
    expect(target.events[1]).toMatchObject({
      eventType: "checkout.expired",
      metadata: { checkout_intent_id: "intent_expired" },
    });
  });

  it("preserves the subscription and payment on async checkout failure", async () => {
    const target = sink();
    const checkoutRetrieve = vi.fn(async () => ({ line_items: { data: [] } }));
    const subscriptionRetrieve = vi.fn(async () => subscriptionFixture());
    await handleStripeWebhook(
      event("checkout.session.async_payment_failed", {
        id: "cs_1",
        mode: "subscription",
        payment_status: "unpaid",
        subscription: "sub_1",
        payment_intent: "pi_1",
        amount_total: 3239,
        total_details: { amount_tax: 240 },
        currency: "usd",
      }),
      target,
      fakeStripe({ checkoutRetrieve, subscriptionRetrieve }),
    );
    expect(checkoutRetrieve).toHaveBeenCalledOnce();
    expect(subscriptionRetrieve).toHaveBeenCalledExactlyOnceWith("sub_1");
    expect(target.events).toMatchObject([
      {
        eventType: "payment.failed",
        payment: { providerPaymentId: "pi_1", amountMinor: 2999 },
        subscription: { providerSubscriptionId: "sub_1" },
      },
    ]);
  });

  it("maps failed invoices to canonical failed payments", async () => {
    const target = sink();
    await handleStripeWebhook(
      event("invoice.payment_failed", {
        id: "in_failed",
        billing_reason: "subscription_update",
        parent: {
          type: "subscription_details",
          subscription_details: {
            subscription: "sub_1",
            metadata: { bursar_account_id: "u1" },
          },
        },
        customer: "cus_1",
        subtotal: 1000,
        amount_paid: 0,
        amount_due: 1000,
        total_taxes: [{ amount: 180 }],
        currency: "usd",
        payments: {
          data: [{ payment: { type: "payment_intent", payment_intent: "pi_failed" } }],
        },
      }),
      target,
      fakeStripe(),
    );

    expect(target.events[0]).toMatchObject({
      eventType: "payment.failed",
      invoice: expect.objectContaining({ providerInvoiceId: "in_failed" }),
      subscription: expect.objectContaining({ cyclePayment: false }),
      payment: {
        providerPaymentId: "pi_failed",
        amountMinor: 1000,
        taxMinor: 180,
        currency: "USD",
        status: "failed",
        refs: { priceId: "price_pro", productId: "prod_pro" },
      },
    });
  });

  it.each([false, -1, 0.5, null])(
    "rejects an invalid individual invoice tax amount",
    async (amount) => {
      const target = sink();
      await expect(
        handleStripeWebhook(
          event("invoice.payment_failed", {
            id: "in_invalid_tax",
            parent: { subscription_details: { subscription: "sub_1" } },
            subtotal: 100,
            amount_paid: 0,
            amount_due: 100,
            currency: "usd",
            total_taxes: [{ amount }],
            payments: { data: [{ payment: { payment_intent: "pi_failed" } }] },
          }),
          target,
          fakeStripe(),
        ),
      ).rejects.toThrow(/total_taxes.amount/);
      expect(target.events).toHaveLength(0);
    },
  );

  it("retains the invoice identity when a failed invoice has no expanded payment", async () => {
    const target = sink();
    await handleStripeWebhook(
      event("invoice.payment_failed", {
        id: "in_without_payment",
        amount_paid: 0,
        amount_due: 1000,
        billing_reason: "subscription_cycle",
        parent: {
          type: "subscription_details",
          subscription_details: { subscription: "sub_1", metadata: { bursar_account_id: "u1" } },
        },
        customer: "cus_1",
        subtotal: 1000,
        currency: "usd",
      }),
      target,
      fakeStripe(),
    );
    expect(target.events[0]).toMatchObject({
      eventType: "invoice.payment_failed",
      invoice: expect.objectContaining({ providerInvoiceId: "in_without_payment" }),
    });
    expect(target.events[0]?.payment).toBeUndefined();
  });

  it.each([
    {
      has_more: false,
      data: [
        { payment: { payment_intent: "pi_attempt_1" } },
        { payment: { payment_intent: "pi_attempt_2" } },
      ],
    },
    { has_more: true, data: [{ payment: { payment_intent: "pi_attempt_1" } }] },
  ])("does not attribute a failed invoice to an ambiguous payment attempt", async (payments) => {
    const target = sink();
    await handleStripeWebhook(
      event("invoice.payment_failed", {
        id: "in_ambiguous",
        billing_reason: "subscription_cycle",
        parent: {
          type: "subscription_details",
          subscription_details: { subscription: "sub_1", metadata: { bursar_account_id: "u1" } },
        },
        customer: "cus_1",
        subtotal: 1000,
        amount_paid: 0,
        amount_due: 1000,
        currency: "usd",
        payments,
      }),
      target,
      fakeStripe(),
    );
    expect(target.events[0]).toMatchObject({
      eventType: "invoice.payment_failed",
      invoice: { providerInvoiceId: "in_ambiguous" },
    });
    expect(target.events[0]?.payment).toBeUndefined();
  });

  it("maps terminal auto-recharge PaymentIntent outcomes", async () => {
    const target = sink();
    const stripe = fakeStripe();
    const outcomes = [
      ["payment_intent.succeeded", "payment.succeeded", "succeeded"],
      ["payment_intent.payment_failed", "payment.failed", "failed"],
      ["payment_intent.canceled", "payment.failed", "canceled"],
    ] as const;

    for (const [providerEvent, billingEvent, status] of outcomes) {
      await handleStripeWebhook(
        event(providerEvent, {
          id: `pi_${status}`,
          amount: 500,
          currency: "usd",
          metadata: {
            auto_recharge_attempt_id: "attempt_1",
            bursar_account_id: "u1",
            price_id: "price_topup",
          },
        }),
        target,
        stripe,
      );
      expect(target.events.at(-1)).toMatchObject({
        eventType: billingEvent,
        accountId: "u1",
        payment: {
          providerPaymentId: `pi_${status}`,
          status,
          refs: { priceId: "price_topup" },
        },
      });
    }
  });

  it("maps Stripe dispute creation and closure", async () => {
    const target = sink();
    const stripe = fakeStripe();
    const dispute = {
      id: "dp_1",
      payment_intent: "pi_1",
      charge: "ch_1",
      status: "needs_response",
      reason: "fraudulent",
      metadata: { bursar_account_id: "u1" },
    };

    await handleStripeWebhook(event("charge.dispute.created", dispute), target, stripe);
    await handleStripeWebhook(
      event("charge.dispute.closed", { ...dispute, status: "won" }),
      target,
      stripe,
    );

    expect(target.events).toMatchObject([
      {
        eventType: "dispute.created",
        accountId: "u1",
        dispute: {
          providerDisputeId: "dp_1",
          providerPaymentId: "pi_1",
          status: "needs_response",
          reason: "fraudulent",
        },
      },
      {
        eventType: "dispute.closed",
        dispute: { providerDisputeId: "dp_1", status: "won" },
      },
    ]);
  });

  it("propagates transient Stripe retrieval failures for webhook retries", async () => {
    const target = sink();
    const error = new Error("Stripe temporarily unavailable");
    const stripe = fakeStripe({
      checkoutRetrieve: async () => Promise.reject(error),
    });

    await expect(
      handleStripeWebhook(
        event("checkout.session.completed", {
          id: "cs_retry",
          mode: "payment",
          payment_status: "paid",
          payment_intent: "pi_retry",
          amount_subtotal: 1000,
          amount_total: 1000,
          currency: "usd",
        }),
        target,
        stripe,
      ),
    ).rejects.toBe(error);
    expect(target.events).toEqual([]);
  });

  it("ignores unsupported Stripe events", async () => {
    const target = sink();
    await handleStripeWebhook(event("charge.succeeded", {}), target, fakeStripe());
    expect(target.events).toEqual([]);
  });
});

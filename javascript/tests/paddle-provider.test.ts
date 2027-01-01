import { describe, expect, it, vi } from "vitest";
import { ProviderCapabilityNotSupportedError, ProviderResponseError } from "../src/errors.js";
import { PaddleProvider } from "../src/providers/paddle/index.js";
import type { CheckoutParams } from "../src/providers/types.js";
import {
  makePaddleProvider,
  paddleCheckoutUrl,
  paddleCycle,
  paddlePeriod,
  paddlePrice,
  paddleSubscription,
  paddleTopup,
} from "./helpers/paddle-fixtures.js";

const eventSink = { ingestBillingEvent: async () => ({ handled: true }) };
const provider = makePaddleProvider(eventSink);
const { data } = paddleTopup;
const checkout: CheckoutParams = {
  type: "credit_pack",
  accountId: data.custom_data.bursar_account_id,
  customerId: data.customer_id,
  productId: paddlePrice.id,
  quantity: 2,
  returnUrl: "https://app.example/return",
  cancelUrl: "https://app.example/cancel",
  metadata: { ...data.custom_data, bursar_account_id: "untrusted" },
  idempotencyKey: "purchase",
};
const plan = {
  providerSubscriptionId: paddleSubscription.id,
  productId: "pri_new",
  prorationBillingMode: "prorated_immediately" as const,
};
const cancel = { action: "cancel", effective_at: paddlePeriod.ends_at };
const customerId = data.customer_id;
const portal = {
  customer_id: customerId,
  urls: {
    general: { overview: "https://customer.test/home" },
    subscriptions: [
      {
        id: paddleSubscription.id,
        update_subscription_payment_method: "https://customer.test/update",
        view_subscription: "https://customer.test/subscription",
      },
    ],
  },
};

function paddleApi() {
  const request = vi
    .spyOn(globalThis, "fetch")
    .mockRejectedValue(new Error("Unexpected Paddle request"));
  const respond = <T>(value: T) => request.mockResolvedValueOnce(Response.json({ data: value }));
  const body = (index: number) => JSON.parse(String(request.mock.calls[index]?.[1]?.body));
  return { request, respond, body };
}

describe("Paddle Billing via the official Node SDK", () => {
  it("requires a webhook secret and an approved HTTPS checkout page", () => {
    expect(() => new PaddleProvider({ eventSink, getClient: vi.fn(), webhookSecret: " " })).toThrow(
      "webhookSecret",
    );
    expect(() => makePaddleProvider(eventSink, "http://insecure.test")).toThrow();
    expect(() => makePaddleProvider(eventSink, "https://user@checkout.test")).toThrow();
  });

  it("creates an automatic transaction with the catalog price, account and approved payment link", async ({
    onTestFinished,
  }) => {
    const { request, respond, body } = paddleApi();
    onTestFinished(() => request.mockRestore());
    respond(paddlePrice);
    respond({ ...data, checkout: { url: "https://app.example/pay?_ptxn=abc" } });
    const result = await makePaddleProvider(eventSink, paddleCheckoutUrl).createCheckoutSession(
      checkout,
    );
    expect(result).toEqual({
      url: "https://app.example/pay?_ptxn=abc",
      providerSessionId: data.id,
      customerId,
    });
    expect(body(1)).toEqual({
      collection_mode: "automatic",
      checkout: { url: paddleCheckoutUrl },
      items: [{ price_id: paddlePrice.id, quantity: 2 }],
      custom_data: data.custom_data,
      customer_id: customerId,
    });
    expect(request.mock.calls[1]?.[0]).toMatch(
      /^https:\/\/sandbox-api\.paddle\.com\/transactions/u,
    );
  });

  it("validates catalog trials and refuses paid or mismatched trials before creating the transaction", async ({
    onTestFinished,
  }) => {
    const { request, respond } = paddleApi();
    onTestFinished(() => request.mockRestore());
    const trial = { unit: "day" as const, count: 7 };
    const subscription = {
      ...checkout,
      type: "subscription" as const,
      quantity: 1,
      trial,
    };
    const price = {
      ...paddlePrice,
      billing_cycle: paddleCycle,
      trial_period: { interval: "day", frequency: 7 },
    };
    respond(price);
    respond({ ...data, checkout: { url: paddleCheckoutUrl } });
    await expect(provider.createCheckoutSession(subscription)).resolves.toMatchObject({
      providerSessionId: data.id,
    });
    respond(price);
    await expect(
      provider.createCheckoutSession({ ...subscription, trial: undefined }),
    ).rejects.toThrow("trial");
    respond({
      ...price,
      trial_period: { ...price.trial_period, unit_price: { amount: "25", currency_code: "USD" } },
    });
    await expect(provider.createCheckoutSession(subscription)).rejects.toThrow("trial");
    respond(paddlePrice);
    await expect(provider.createCheckoutSession(subscription)).rejects.toThrow("trial");
    await expect(provider.createCheckoutSession({ ...subscription, quantity: 2 })).rejects.toThrow(
      "quantity",
    );
    await expect(provider.createCheckoutSession({ ...checkout, quantity: 0 })).rejects.toThrow();
    await expect(
      provider.createCheckoutSession({ ...checkout, idempotencyKey: " " }),
    ).rejects.toThrow();
    expect(request).toHaveBeenCalledTimes(5);
  });

  it("rejects a missing checkout URL or an unexpected provider customer", async ({
    onTestFinished,
  }) => {
    const { request, respond } = paddleApi();
    onTestFinished(() => request.mockRestore());
    for (const response of [
      data,
      { ...data, customer_id: "ctm_other", checkout: { url: paddleCheckoutUrl } },
    ]) {
      respond(paddlePrice);
      respond(response);
      await expect(provider.createCheckoutSession(checkout)).rejects.toBeInstanceOf(
        ProviderResponseError,
      );
    }
  });

  it.each([
    ["completed", "succeeded"],
    ["paid", "processing"],
    ["canceled", "cancelled"],
    ["past_due", "failed"],
    ["ready", "requires_customer_action"],
    ["draft", "requires_customer_action"],
    ["billed", "requires_customer_action"],
  ])("checks the provider state for %s transactions", async (status, paymentStatus) => {
    const { request, respond } = paddleApi();
    try {
      respond({ ...data, status });
      await expect(provider.getCheckoutSessionStatus(data.id)).resolves.toEqual({ paymentStatus });
    } finally {
      request.mockRestore();
    }
  });

  it("only treats a 404 as a missing transaction", async ({ onTestFinished }) => {
    const { request } = paddleApi();
    onTestFinished(() => request.mockRestore());
    const error = { error: { type: "request_error", code: "not_found", detail: "missing" } };
    request.mockResolvedValueOnce(Response.json(error, { status: 404 }));
    request.mockResolvedValueOnce(Response.json(error, { status: 503 }));
    await expect(provider.getCheckoutSessionStatus(data.id)).resolves.toBeNull();
    await expect(provider.getCheckoutSessionStatus(data.id)).rejects.toMatchObject({ status: 503 });
    await expect(provider.getCheckoutSessionStatus("txn_../bad")).rejects.toThrow();
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("creates a customer, portal link and subscription-specific payment update link", async ({
    onTestFinished,
  }) => {
    const { request, respond, body } = paddleApi();
    onTestFinished(() => request.mockRestore());
    respond({ id: customerId });
    await expect(
      provider.createCustomer({
        name: "Buyer",
        email: "buyer@example.org",
        metadata: { key: "value" },
        idempotencyKey: "create",
      }),
    ).resolves.toEqual({ customerId });
    expect(body(0)).toEqual({
      name: "Buyer",
      email: "buyer@example.org",
      custom_data: { key: "value" },
    });
    respond(portal);
    const params = { customerId, returnUrl: checkout.returnUrl };
    await expect(provider.createCustomerPortalSession(params)).resolves.toEqual({
      url: "https://customer.test/home",
    });
    respond(portal);
    await expect(
      provider.createUpdatePaymentMethodSession({
        ...params,
        subscriptionId: paddleSubscription.id,
      }),
    ).resolves.toEqual({ url: "https://customer.test/update" });
    expect(body(2)).toEqual({ subscription_ids: [paddleSubscription.id] });
    respond(portal);
    await expect(
      provider.createSubscriptionPortalSession({
        ...params,
        subscriptionId: paddleSubscription.id,
      }),
    ).resolves.toEqual({ url: "https://customer.test/subscription" });
    expect(body(3)).toEqual({ subscription_ids: [paddleSubscription.id] });
    respond(portal);
    await expect(
      provider.createSubscriptionPortalSession({
        ...params,
        subscriptionId: "sub_other",
      }),
    ).rejects.toBeInstanceOf(ProviderResponseError);
    respond({ ...portal, customer_id: "ctm_other" });
    await expect(
      provider.createSubscriptionPortalSession({
        ...params,
        subscriptionId: paddleSubscription.id,
      }),
    ).rejects.toBeInstanceOf(ProviderResponseError);
    respond(portal);
    await expect(
      provider.createUpdatePaymentMethodSession({
        ...params,
        subscriptionId: "sub_other",
      }),
    ).rejects.toBeInstanceOf(ProviderResponseError);
    respond({ ...portal, customer_id: "ctm_other" });
    await expect(provider.createCustomerPortalSession(params)).rejects.toBeInstanceOf(
      ProviderResponseError,
    );
  });

  it("lists only displayable customer cards across all pages", async ({ onTestFinished }) => {
    const { request } = paddleApi();
    onTestFinished(() => request.mockRestore());
    const card = {
      id: "paymtd_1",
      customer_id: customerId,
      type: "card",
      card: { type: "visa", last4: "4242", expiry_month: 3, expiry_year: 2032 },
    };
    request.mockResolvedValueOnce(
      Response.json({
        data: [{ ...card, type: "paypal" }],
        meta: {
          pagination: { has_more: true, next: "https://sandbox-api.paddle.com/customers/next" },
        },
      }),
    );
    request.mockResolvedValueOnce(
      Response.json({
        data: [card, { ...card, id: "paymtd_2" }],
        meta: { pagination: { has_more: false } },
      }),
    );
    await expect(provider.listPaymentMethods(customerId)).resolves.toEqual([
      { id: card.id, brand: "visa", last4: "4242", expiryMonth: 3, expiryYear: 2032 },
    ]);
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("loads invoice PDFs only by verified transaction IDs", async ({ onTestFinished }) => {
    const { request, respond } = paddleApi();
    onTestFinished(() => request.mockRestore());
    const pdf = { url: "https://invoice.test/1.pdf" };
    respond(pdf);
    await expect(
      provider.getInvoiceUrl({ providerInvoiceId: null, providerPaymentId: data.id }),
    ).resolves.toEqual(pdf);
    expect(request.mock.calls[0]?.[0]).toContain(`/transactions/${data.id}/invoice`);
    await expect(
      provider.getInvoiceUrl({ providerInvoiceId: null, providerPaymentId: null }),
    ).resolves.toBeNull();
    await expect(
      provider.getInvoiceUrl({ providerInvoiceId: "txn_else", providerPaymentId: data.id }),
    ).rejects.toThrow("Conflicting");
  });

  it("schedules and removes cancellation while preserving unrelated changes", async ({
    onTestFinished,
  }) => {
    const { request, respond, body } = paddleApi();
    onTestFinished(() => request.mockRestore());
    const scheduled = { ...paddleSubscription, scheduled_change: cancel };
    respond(paddleSubscription);
    respond(scheduled);
    await provider.cancelSubscription(paddleSubscription.id, "cancel");
    expect(body(1)).toEqual({ effective_from: "next_billing_period" });
    respond(scheduled);
    await provider.cancelSubscription(paddleSubscription.id, "cancel");
    respond(scheduled);
    respond(paddleSubscription);
    await provider.reactivateSubscription(paddleSubscription.id, "undo");
    expect(body(4)).toEqual({ scheduled_change: null });
    respond({ ...paddleSubscription, scheduled_change: { ...cancel, action: "pause" } });
    await expect(
      provider.reactivateSubscription(paddleSubscription.id, "undo"),
    ).rejects.toBeInstanceOf(ProviderCapabilityNotSupportedError);
    expect(request).toHaveBeenCalledTimes(6);
  });

  it("uses provider settlement totals, matching tax and line proration, then replaces the single recurring price", async ({
    onTestFinished,
  }) => {
    const { request, respond, body } = paddleApi();
    onTestFinished(() => request.mockRestore());
    const details = {
      ...data.details,
      totals: { ...data.details.totals, credit: "300", grand_total: "900", grand_total_tax: "150" },
      line_items: data.details.line_items.map((item) => ({
        ...item,
        proration: { rate: "0.75", billing_period: paddlePeriod },
      })),
    };
    respond(paddleSubscription);
    respond({
      ...paddleSubscription,
      immediate_transaction: { billing_period: paddlePeriod, details, adjustments: [] },
      recurring_transaction_details: data.details,
      next_billed_at: paddlePeriod.ends_at,
    });
    const quote = await provider.previewChangePlan({
      ...plan,
      prorationBillingMode: "prorated_immediately_keep_cycle",
    });
    expect(quote).toMatchObject({
      totalAmount: 1200,
      settlementAmount: 900,
      currency: "USD",
      customerCredits: 300,
      taxAmount: 150,
      recurringAmount: 1200,
      nextBillingDate: paddlePeriod.ends_at,
      lineItems: [
        {
          productId: paddlePrice.id,
          prorationFactor: 0.75,
          unitPrice: 500,
          subtotal: 1000,
          tax: 200,
          quantity: 2,
        },
      ],
    });
    expect(body(1)).toEqual({
      items: [{ price_id: plan.productId, quantity: 1 }],
      proration_billing_mode: "prorated_immediately",
    });
    respond(paddleSubscription);
    respond({
      ...paddleSubscription,
      items: paddleSubscription.items.map((item) => ({
        ...item,
        price: { ...item.price, id: plan.productId },
      })),
    });
    await provider.changePlan({
      ...plan,
      prorationBillingMode: "prorated_immediately_keep_cycle",
      idempotencyKey: "update",
      metadata: { plan_slug: "new" },
    });
    expect(body(3)).toEqual({
      ...body(1),
      custom_data: { ...data.custom_data, plan_slug: "new" },
      on_payment_failure: "prevent_change",
    });
  });

  it("rejects a plan change response with an unexpected seat count", async ({ onTestFinished }) => {
    const { request, respond } = paddleApi();
    onTestFinished(() => request.mockRestore());
    respond(paddleSubscription);
    respond({
      ...paddleSubscription,
      items: paddleSubscription.items.map((item) => ({
        ...item,
        quantity: 2,
        price: { ...item.price, id: plan.productId },
      })),
    });
    await expect(provider.changePlan({ ...plan, idempotencyKey: "update" })).rejects.toBeInstanceOf(
      ProviderResponseError,
    );
  });

  it("never drops add-ons or treats deferred payment as a scheduled plan change", async ({
    onTestFinished,
  }) => {
    const { request, respond } = paddleApi();
    onTestFinished(() => request.mockRestore());
    await expect(
      provider.previewChangePlan({ ...plan, effectiveAt: "next_billing_date" }),
    ).rejects.toBeInstanceOf(ProviderCapabilityNotSupportedError);
    respond({
      ...paddleSubscription,
      items: [...paddleSubscription.items, ...paddleSubscription.items],
    });
    await expect(provider.changePlan({ ...plan, idempotencyKey: "update" })).rejects.toBeInstanceOf(
      ProviderCapabilityNotSupportedError,
    );
    expect(request).toHaveBeenCalledTimes(1);
  });
});

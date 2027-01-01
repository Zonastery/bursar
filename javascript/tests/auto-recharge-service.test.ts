import { Decimal } from "decimal.js";
import { expect, it, vi } from "vitest";
import {
  AutoRechargeService,
  type AutoRechargeStore,
} from "../src/billing/auto-recharge-service.js";
import type { PaymentProvider } from "../src/providers/types.js";
import { SavedPaymentChargeRejectedError } from "../src/providers/types.js";
import type Stripe from "stripe";
import type { DodoClient } from "../src/providers/dodo/client-contract.js";
import { DodoProvider } from "../src/providers/dodo/provider.js";
import { StripeProvider } from "../src/providers/stripe/provider.js";

function testStripeClient<T>(client: T): Stripe {
  // SAFETY: Each fixture implements the Stripe methods used by its failure path.
  return client as Stripe;
}

function testDodoClient<T>(client: T): DodoClient {
  // SAFETY: Each fixture implements the Dodo methods used by its failure path.
  return client as DodoClient;
}

function fixture() {
  const provider: PaymentProvider = {
    provider: "stripe",
    createCheckoutSession: vi.fn(),
    handleWebhook: vi.fn(),
    listPaymentMethods: vi.fn().mockResolvedValue([
      {
        id: "pm",
        last4: "4242",
        brand: "visa",
        expiryMonth: 12,
        expiryYear: 2030,
        isDefault: true,
      },
    ]),
    chargeSavedPaymentMethod: vi.fn().mockResolvedValue({
      providerPaymentId: "pay",
      status: "processing",
      amountMinor: 500,
      currency: "USD",
    }),
  };
  const store: AutoRechargeStore = {
    autoRechargeDecision: vi.fn().mockResolvedValue("due"),
    getAutoRechargeStatus: vi.fn().mockResolvedValue({ enabled: true, provider: "stripe" }),
    enableAutoRecharge: vi.fn().mockResolvedValue("enabled"),
    disableAutoRecharge: vi.fn().mockResolvedValue(true),
    pauseAutoRecharge: vi.fn().mockResolvedValue(true),
    resumeAutoRecharge: vi.fn().mockResolvedValue(true),
    claimAutoRechargeAttempt: vi.fn().mockResolvedValue({
      id: "attempt",
      userId: "user",
      provider: "stripe",
      providerProductId: "price",
      quantity: 2,
      quotedAmountMinor: 500,
      taxBehavior: "unspecified",
      currency: "USD",
    }),
    updateAutoRechargeAttempt: vi.fn().mockResolvedValue(true),
    getBillingCustomerByUserId: vi
      .fn()
      .mockResolvedValue({ provider: "stripe", providerCustomerId: "customer" }),
  };
  return { provider, store, service: new AutoRechargeService(store) };
}

it("uses database decisions and never resubmits an in-flight attempt", async () => {
  const { provider, store, service } = fixture();
  vi.mocked(store.autoRechargeDecision).mockResolvedValue("already_processing");
  await expect(service.processIfNeeded({ userId: "user", provider })).resolves.toEqual({
    outcome: "already_processing",
  });
  expect(provider.chargeSavedPaymentMethod).not.toHaveBeenCalled();
});

it("sends the claimed terms and binds the provider result", async () => {
  const { provider, store, service } = fixture();
  await expect(service.processIfNeeded({ userId: "user", provider })).resolves.toMatchObject({
    outcome: "submitted",
  });
  expect(provider.chargeSavedPaymentMethod).toHaveBeenCalledWith(
    expect.objectContaining({
      productId: "price",
      quantity: 2,
      expectedAmountMinor: 500,
      expectedCurrency: "USD",
      expectedTaxBehavior: "unspecified",
      idempotencyKey: "auto-recharge:attempt",
      metadata: expect.objectContaining({ auto_recharge_attempt_id: "attempt" }),
    }),
  );
  expect(store.updateAutoRechargeAttempt).toHaveBeenCalledWith({
    userId: "user",
    id: "attempt",
    state: "processing",
    providerAttemptId: "pay",
  });
});

it("records unknown transport outcomes without claiming a second charge", async () => {
  const { provider, store, service } = fixture();
  vi.mocked(provider.chargeSavedPaymentMethod!).mockRejectedValue(new Error("network"));
  await expect(service.processIfNeeded({ userId: "user", provider })).rejects.toThrow("network");
  expect(store.updateAutoRechargeAttempt).toHaveBeenCalledWith(
    expect.objectContaining({ state: "unknown", userId: "user" }),
  );
});

it("records a known pre-charge rejection as failed", async () => {
  const { provider, store, service } = fixture();
  vi.mocked(provider.chargeSavedPaymentMethod!).mockRejectedValue(
    new SavedPaymentChargeRejectedError(),
  );
  await expect(service.processIfNeeded({ userId: "user", provider })).resolves.toEqual({
    outcome: "failed",
  });
  expect(store.updateAutoRechargeAttempt).toHaveBeenCalledWith(
    expect.objectContaining({ state: "failed", failureCode: "provider_terms_rejected" }),
  );
});

it.each([
  ["stripe", "lookup"],
  ["stripe", "invalid"],
  ["stripe", "charge"],
  ["dodo", "lookup"],
  ["dodo", "invalid"],
  ["dodo", "charge"],
  ["dodo", "postcharge"],
] as const)("classifies %s %s failures by charge boundary", async (kind, phase) => {
  const { provider: originalProvider, store, service } = fixture();
  const provider: PaymentProvider = { ...originalProvider, provider: kind };
  store.getAutoRechargeStatus = vi.fn().mockResolvedValue({ enabled: true, provider: kind });
  vi.mocked(store.getBillingCustomerByUserId).mockResolvedValue({
    provider: kind,
    providerCustomerId: "customer",
  });
  vi.mocked(store.claimAutoRechargeAttempt).mockResolvedValue({
    id: "attempt",
    userId: "user",
    provider: kind,
    providerProductId: "price",
    quantity: 2,
    quotedAmountMinor: 500,
    currency: "USD",
    taxBehavior: "exclusive",
  });
  const error = new Error("network");
  const create =
    phase === "charge"
      ? vi.fn().mockRejectedValue(error)
      : vi.fn().mockResolvedValue({ payment_id: "pay" });
  const retrieve = phase === "lookup" ? vi.fn().mockRejectedValue(error) : vi.fn();
  const eventSink = { ingestBillingEvent: async () => ({ handled: true, action: "ok" }) };
  if (kind === "stripe") {
    if (phase !== "lookup")
      retrieve.mockResolvedValue({
        unit_amount: 250,
        currency: phase === "invalid" ? null : "usd",
        tax_behavior: "exclusive",
      });
    const client = testStripeClient({ prices: { retrieve }, paymentIntents: { create } });
    const adapter = new StripeProvider({
      getClient: () => client,
      webhookSecret: "secret",
      eventSink,
    });
    provider.chargeSavedPaymentMethod = adapter.chargeSavedPaymentMethod.bind(adapter);
  } else {
    if (phase !== "lookup")
      retrieve.mockResolvedValue({
        pricing_mode: null,
        price:
          phase === "invalid"
            ? null
            : {
                type: "one_time_price",
                price: 250,
                currency: "USD",
                tax_inclusive: false,
              },
      });
    const client = testDodoClient({
      products: { retrieve },
      checkoutSessions: { create },
      payments: { retrieve: vi.fn().mockRejectedValue(error) },
    });
    const adapter = new DodoProvider({ getClient: () => client, webhookKey: "key", eventSink });
    provider.chargeSavedPaymentMethod = adapter.chargeSavedPaymentMethod.bind(adapter);
  }
  if (phase === "lookup") {
    await expect(
      provider.chargeSavedPaymentMethod!({
        customerId: "customer",
        paymentMethodId: "pm",
        productId: "price",
        quantity: 2,
        expectedAmountMinor: 500,
        expectedCurrency: "USD",
        expectedTaxBehavior: "exclusive",
        metadata: {},
        idempotencyKey: "test",
      }),
    ).rejects.toMatchObject({ cause: error });
  }
  if (phase === "lookup" || phase === "invalid") {
    await expect(service.processIfNeeded({ userId: "user", provider })).resolves.toEqual({
      outcome: "failed",
    });
    expect(create).not.toHaveBeenCalled();
    expect(store.updateAutoRechargeAttempt).toHaveBeenCalledWith(
      expect.objectContaining({ state: "failed" }),
    );
  } else {
    await expect(service.processIfNeeded({ userId: "user", provider })).rejects.toBe(error);
    expect(create).toHaveBeenCalledOnce();
    expect(store.updateAutoRechargeAttempt).toHaveBeenCalledWith(
      expect.objectContaining({ state: "unknown" }),
    );
  }
});

it("passes enrollment terms to the database and maps rejected terms", async () => {
  const { provider, store, service } = fixture();
  vi.mocked(store.enableAutoRecharge).mockResolvedValue("out_of_range");
  const threshold = new Decimal(10);
  await expect(
    service.enable({ userId: "user", provider, topupKey: "small", quantity: 2, threshold }),
  ).rejects.toMatchObject({ code: "AUTO_RECHARGE_TERMS_OUT_OF_RANGE" });
  expect(store.enableAutoRecharge).toHaveBeenCalledWith("user", "stripe", "small", 2, threshold);
});

it("pauses an account whose saved payment method disappeared", async () => {
  const { provider, store, service } = fixture();
  vi.mocked(provider.listPaymentMethods!).mockResolvedValue([]);
  await expect(service.processIfNeeded({ userId: "user", provider })).resolves.toEqual({
    outcome: "payment_method_required",
  });
  expect(store.pauseAutoRecharge).toHaveBeenCalledWith("user", "payment_method_required");
});

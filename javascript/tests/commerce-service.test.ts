import { Decimal } from "decimal.js";
import { describe, expect, it, vi, type Mocked } from "vitest";

import type { BillingCapability } from "../src/billing/contracts.js";
import type {
  BillingSubscriptionChange,
  BillingSubscriptionState,
  CheckoutIntent,
} from "../src/billing/types/index.js";
import {
  CheckoutConflictError,
  CheckoutCompletedError,
  CoreBillingDataUnavailableError,
  InvalidOfferQuantityError,
  ProviderCapabilityNotSupportedError,
  QuoteChangedError,
  UnknownOfferError,
} from "../src/commerce/errors.js";
import { CommerceService, type CommerceCredits } from "../src/commerce/service.js";
import type { CommerceOptions } from "../src/commerce/types.js";
import type { PaymentProvider } from "../src/providers/types.js";
import { ProviderOperationOutcomeUnknownError } from "../src/providers/types.js";
import { BillingService } from "../src/billing/billing-service.js";
import type { BillingStore } from "../src/billing/billing-store.js";

function catalog() {
  return {
    version: 1,
    catalog: { default_plan: "basic" },
    credits: {
      buckets: { general: { priority: 10 } },
      default_bucket: "general",
    },
    entitlements: { features: {} },
    plans: {
      basic: {
        display_name: "Basic",
        rank: 0,
        allowed_operations: "none",
        features: {},
        quotas: {},
      },
      peer: {
        display_name: "Peer",
        rank: 0,
        allowed_operations: "none",
        features: {},
        quotas: {},
      },
      pro: {
        display_name: "Pro",
        rank: 1,
        allowed_operations: "none",
        features: {},
        quotas: {},
      },
    },
    commerce: {
      providers: {
        alpha: { type: "custom", adapter: "alpha" },
        beta: { type: "custom", adapter: "beta" },
      },
      offers: {
        basic_month: {
          type: "subscription",
          display_name: "Basic monthly",
          plan: "basic",
          billing_interval: { unit: "month", count: 1 },
          price: { amount_minor: 1000, currency: "USD" },
          providers: {
            alpha: {
              type: "custom_object",
              object_kind: "subscription",
              external_id: "alpha-basic-month",
            },
          },
        },
        basic_year: {
          type: "subscription",
          display_name: "Basic yearly",
          plan: "basic",
          billing_interval: { unit: "year", count: 1 },
          price: { amount_minor: 10_000, currency: "USD" },
          providers: {
            alpha: {
              type: "custom_object",
              object_kind: "subscription",
              external_id: "alpha-basic-year",
            },
          },
        },
        peer_month: {
          type: "subscription",
          display_name: "Peer monthly",
          plan: "peer",
          billing_interval: { unit: "month", count: 1 },
          price: { amount_minor: 1000, currency: "USD" },
          providers: {
            alpha: {
              type: "custom_object",
              object_kind: "subscription",
              external_id: "alpha-peer-month",
            },
          },
        },
        pro_month: {
          type: "subscription",
          display_name: "Pro monthly",
          plan: "pro",
          billing_interval: { unit: "month", count: 1 },
          price: { amount_minor: 2000, currency: "USD" },
          providers: {
            alpha: {
              type: "custom_object",
              object_kind: "subscription",
              external_id: "alpha-pro-month",
            },
          },
        },
        pack: {
          type: "topup",
          display_name: "Credit pack",
          credits_per_unit: "100",
          quantity: { minimum: 2, maximum: 5, default: 2 },
          bucket: "general",
          price: { amount_minor: 500, currency: "USD" },
          providers: {
            beta: {
              type: "custom_object",
              object_kind: "one_time",
              external_id: "beta-pack",
            },
          },
        },
      },
      subscription_changes: {
        upgrade: {
          effective: "immediate",
          proration: "prorated",
          payment_failure: "prevent_change",
        },
        downgrade: {
          effective: "renewal",
          proration: "none",
          payment_failure: "prevent_change",
        },
        lateral: {
          effective: "immediate",
          proration: "prorated",
          payment_failure: "prevent_change",
        },
        cadence_change: {
          effective: "renewal",
          proration: "none",
          payment_failure: "prevent_change",
        },
      },
    },
  };
}

function testBillingCapability<TCapability>(capability: TCapability): Mocked<BillingCapability> {
  // SAFETY: The commerce fixture implements the BillingCapability methods used by this suite.
  return capability as Mocked<BillingCapability>;
}

function testCommerceCredits<TCredits>(credits: TCredits): Mocked<CommerceCredits> {
  // SAFETY: The commerce fixture implements the CommerceCredits methods used by this suite.
  return credits as Mocked<CommerceCredits>;
}

function testPaymentStore<TStore>(store: TStore): BillingStore {
  // SAFETY: The fixture implements the single billing-store method exercised by the ownership check.
  return store as BillingStore;
}

function provider(name = "alpha"): PaymentProvider {
  return {
    provider: name,
    createCheckoutSession: vi.fn(async (params) => ({
      url: `https://checkout.example/${params.productId}`,
      providerSessionId: "session-1",
      customerId: "customer-1",
    })),
    handleWebhook: vi.fn(async () => ({
      received: true,
      retryable: false,
      provider: name,
      eventId: "event-1",
      eventType: "payment.succeeded",
    })),
    cancelSubscription: vi.fn(async () => undefined),
    reactivateSubscription: vi.fn(async () => undefined),
    previewChangePlan: vi.fn(async () => ({
      totalAmount: 100,
      settlementAmount: 100,
      currency: "usd",
      lineItems: [],
      effectiveAt: "2026-08-01T00:00:00.000Z",
      nextBillingDate: "2026-09-01T00:00:00.000Z",
    })),
    changePlan: vi.fn(async () => ({ providerOperationId: "change-1" })),
    cancelScheduledPlanChange: vi.fn(async () => undefined),
    createCustomerPortalSession: vi.fn(async () => ({
      url: "https://portal.example/session",
    })),
    listPaymentMethods: vi.fn(async () => []),
    getInvoiceUrl: vi.fn(async () => ({
      url: "https://invoice.example/document",
    })),
  };
}

function intent(overrides: Partial<CheckoutIntent> = {}): CheckoutIntent {
  return {
    id: "intent-1",
    subjectId: "subject-1",
    provider: "beta",
    checkoutKind: "credit_topup",
    productKey: "pack",
    requestDigest: "",
    status: "open",
    expiresAt: "2099-01-01T00:00:00.000Z",
    ...overrides,
  };
}

function harness(input?: {
  alpha?: PaymentProvider;
  beta?: PaymentProvider;
  options?: Partial<CommerceOptions>;
}) {
  const alpha = input?.alpha ?? provider("alpha");
  const beta = input?.beta ?? provider("beta");
  const activeDocument = vi.fn(async () => catalog());
  const billingFixture = {
    autoRecharge: {
      getStatus: vi.fn(async () => null),
      enable: vi.fn(async () => null),
      disable: vi.fn(async () => undefined),
      retry: vi.fn(async () => ({ outcome: "above_threshold" })),
      processIfNeeded: vi.fn(async () => ({ outcome: "above_threshold" })),
    },
    getActiveCatalogDocument: activeDocument,
    getActiveCatalogRevision: vi.fn(async () => ({
      id: "00000000-0000-0000-0000-000000000001",
      config: await activeDocument(),
    })),
    getUserSubscription: vi.fn(async () => null),
    getActiveSubscription: vi.fn(async () => null),
    getBlockingSubscription: vi.fn(async () => null),
    getCustomerByUserId: vi.fn(async () => null),
    createOrGetCheckoutIntent: vi.fn(async (value) =>
      intent({ requestDigest: value.requestDigest, provider: value.provider }),
    ),
    updateCheckoutIntent: vi.fn(async () => undefined),
    getCheckoutIntent: vi.fn(async () => null),
    findCheckoutIntent: vi.fn(async () => null),
    upsertCustomer: vi.fn(async () => undefined),
    ingestBillingEvent: vi.fn(async () => ({ processed: true })),
    listBillingInvoices: vi.fn(async () => ({ items: [], nextCursor: null })),
    hasBillingInvoice: vi.fn(async () => false),
    getOwnedBillingPaymentDocument: vi.fn(async () => null),
    findBillingSubscriptionChange: vi.fn(async () => null),
    getOpenBillingSubscriptionChange: vi.fn(async () => null),
    createBillingSubscriptionChange: vi.fn(async (value) => ({
      id: "change-row",
      created: true,
      subscriptionId: "subscription-row",
      fromOfferId: "offer-basic",
      toOfferId: value.toOfferId,
      fromOffer: {
        offerId: "offer-basic",
        offerKey: "basic_month",
        planId: "plan-basic",
        plan: "basic",
        interval: "month",
        intervalCount: 1,
      },
      toOffer: {
        offerId: value.toOfferId,
        offerKey: "pro_month",
        planId: "plan-pro",
        plan: "pro",
        interval: "month",
        intervalCount: 1,
      },
      effectiveAt: value.effectiveAt,
      effective: value.effective,
      state: value.effective === "renewal" ? "scheduled" : "awaiting_payment",
      prorationBehavior: value.prorationBehavior ?? "provider_default",
      idempotencyKey: value.idempotencyKey,
      quoteFingerprint: value.quoteFingerprint ?? null,
      region: value.region ?? null,
    })),
    updateBillingSubscriptionChange: vi.fn(async () => undefined),
    resolveOffer: vi.fn(async () => null),
    resolveOfferByLookup: vi.fn(async (_providerName, lookupKey) => ({
      offerId: `persisted-${lookupKey}`,
      offerKey: lookupKey.replace(/^alpha-/, "").replaceAll("-", "_"),
    })),
    autoRechargeDecision: vi.fn(async () => "disabled"),
    getAutoRechargeStatus: vi.fn(async () => null),
    listDueAutoRecharges: vi.fn(async () => []),
  };
  const billing = testBillingCapability(billingFixture);
  const creditsFixture = {
    getBalance: vi.fn(async () => ({
      balance: new Decimal(25),
      lifetimePurchased: new Decimal(100),
    })),
    getAvailable: vi.fn(async () => ({ available: new Decimal(30) })),
    getBucketBalances: vi.fn(async () => ({
      buckets: [
        {
          bucketKey: "general",
          label: "General",
          priority: 10,
          expires: false,
          balance: new Decimal(30),
        },
      ],
    })),
    getUserPlan: vi.fn(async () => ({
      planKey: "basic",
      entitlements: {},
      allowedOperations: [],
      allowance: {
        amount: new Decimal(10),
        priority: 20,
        resetUnit: "month",
        resetCount: 1,
        resetAnchor: "calendar",
        resetTimezone: "UTC",
      },
    })),
    checkAllowance: vi.fn(async () => ({
      allowed: true,
      allowanceRemaining: new Decimal(5),
      periodStart: null,
      periodEnd: null,
    })),
    listLedgerEntries: vi.fn(async () => ({ items: [], hasMore: false })),
    listUsageEntries: vi.fn(async () => ({ items: [], hasMore: false })),
    listUsageCharges: vi.fn(async () => ({ items: [], nextCursor: null })),
    getLedgerEntry: vi.fn(async () => null),
  };
  const credits = testCommerceCredits(creditsFixture);
  const alphaFactory = vi.fn(async () => alpha);
  const betaFactory = vi.fn(async () => beta);
  const service = new CommerceService(billing, credits, {
    providers: { alpha: alphaFactory, beta: betaFactory },
    ...input?.options,
    providerEnvironment: input?.options?.providerEnvironment ?? "test",
  });
  return {
    service,
    billing,
    credits,
    alpha,
    beta,
    alphaFactory,
    betaFactory,
  };
}

function activeSubscription(
  overrides: Partial<BillingSubscriptionState> = {},
): BillingSubscriptionState {
  return {
    userId: "user-1",
    provider: "alpha",
    providerSubscriptionId: "subscription-1",
    providerCustomerId: "customer-1",
    plan: "basic",
    planRank: 0,
    offerKey: "basic_month",
    interval: "month",
    status: "active" as const,
    providerUpdatedAt: "2025-01-01T00:00:00Z",
    cancelAtPeriodEnd: false,
    ...overrides,
  };
}

describe("CommerceService", () => {
  it.each(["test", "live"] as const)(
    "selects only bound checkout providers in %s",
    async (environment) => {
      const { service, billing, alpha, beta, alphaFactory, betaFactory } = harness({
        options: {
          providerEnvironment: environment,
          defaultProvider: "alpha",
        },
      });
      const config = catalog();
      Object.assign(config.commerce.offers.pack.providers, {
        alpha: {
          type: "custom_object",
          object_kind: "one_time",
          external_id: { live: "alpha-live" },
        },
        beta: {
          type: "custom_object",
          object_kind: "one_time",
          external_id: { test: "beta-test" },
        },
      });
      billing.getActiveCatalogDocument.mockResolvedValue(config);
      const input = {
        subjectId: "actor",
        accountId: "account",
        offerKey: "pack",
        type: "credit_pack" as const,
        returnUrl: "https://return.test",
        cancelUrl: "https://cancel.test",
        operationKey: "test-binding",
      };
      const result = await service.createCheckout(input);
      expect(result.provider).toBe(environment === "test" ? "beta" : "alpha");
      const selected = environment === "test" ? beta : alpha;
      expect(selected.createCheckoutSession).toHaveBeenCalledWith(
        expect.objectContaining({
          productId: environment === "test" ? "beta-test" : "alpha-live",
        }),
      );
      const unavailable = environment === "test" ? "alpha" : "beta";
      await expect(service.createCheckout({ ...input, provider: unavailable })).rejects.toThrow(
        /not available/,
      );
      expect(environment === "test" ? alphaFactory : betaFactory).not.toHaveBeenCalled();
    },
  );

  it("validates the resolved offer and product before creating a provider session", async () => {
    const validateCheckout = vi.fn(async () => {
      throw new Error("price mismatch");
    });
    const { service, alpha } = harness({ options: { validateCheckout } });
    await expect(
      service.createCheckout({
        subjectId: "actor",
        accountId: "account",
        offerKey: "basic_month",
        type: "subscription",
        returnUrl: "https://return.test",
        cancelUrl: "https://cancel.test",
        operationKey: "validate-price",
      }),
    ).rejects.toThrow("price mismatch");
    expect(validateCheckout).toHaveBeenCalledWith(
      expect.objectContaining({
        provider: "alpha",
        productId: "alpha-basic-month",
        offer: expect.objectContaining({ price: expect.objectContaining({ amountMinor: 1000 }) }),
      }),
    );
    expect(alpha.createCheckoutSession).not.toHaveBeenCalled();
  });

  it("enforces region availability and forwards configured trials", async () => {
    const { service, billing, alpha } = harness();
    const config = catalog();
    Object.assign(config.commerce.offers.basic_month, {
      availability: { regions: ["IN"] },
      trial: { unit: "week", count: 2 },
    });
    billing.getActiveCatalogDocument.mockResolvedValue(config);
    const input = {
      subjectId: "actor-1",
      accountId: "account-1",
      offerKey: "basic_month",
      returnUrl: "https://return.test",
      cancelUrl: "https://cancel.test",
      operationKey: "region-trial",
    };
    await expect(service.createCheckout({ ...input, region: "in" })).rejects.toThrow(
      "uppercase ISO",
    );
    await service.createCheckout({ ...input, region: "IN" });
    expect(alpha.createCheckoutSession).toHaveBeenCalledWith(
      expect.objectContaining({ trial: { unit: "week", count: 2 } }),
    );
    expect(billing.createOrGetCheckoutIntent).toHaveBeenCalledWith(
      expect.objectContaining({ region: "IN" }),
    );
  });

  it("summarizes removed subscription plans when entitlements lag billing state", async () => {
    const { service, billing, credits } = harness();
    billing.getUserSubscription.mockResolvedValue(activeSubscription());
    const currentPlan = await credits.getUserPlan("user-1");
    credits.getUserPlan.mockResolvedValue({ ...currentPlan, planKey: null });

    await expect(service.getAccountSubscriptionSummary("user-1")).resolves.toMatchObject({
      planKey: "basic",
      isCurrent: true,
      isEntitled: false,
    });

    billing.getUserSubscription.mockResolvedValue(activeSubscription({ plan: "missing" }));
    await expect(service.getAccountSubscriptionSummary("user-1")).resolves.toMatchObject({
      planKey: "missing",
      isCurrent: true,
    });
  });

  it("lazily selects the provider referenced by an offer without an implicit default", async () => {
    const { service, billing, betaFactory, alphaFactory, beta } = harness();

    const result = await service.createCheckout({
      subjectId: "actor-1",
      accountId: "account-1",
      offerKey: "pack",
      type: "credit_pack",
      returnUrl: "https://app.example/return?intent={intentId}",
      cancelUrl: "https://app.example/cancel?intent={intentId}",
      operationKey: "operation-1",
    });

    expect(result).toMatchObject({
      provider: "beta",
      offerKey: "pack",
      intentId: "intent-1",
    });
    expect(betaFactory).toHaveBeenCalledOnce();
    expect(betaFactory).toHaveBeenCalledWith(
      expect.objectContaining({ providerEnvironment: "test" }),
    );
    expect(alphaFactory).not.toHaveBeenCalled();
    expect(beta.createCheckoutSession).toHaveBeenCalledWith(
      expect.objectContaining({
        accountId: "account-1",
        quantity: 2,
        productId: "beta-pack",
        returnUrl: "https://app.example/return?intent=intent-1",
      }),
    );
    expect(billing.createOrGetCheckoutIntent).toHaveBeenCalledWith(
      expect.objectContaining({ subjectId: "actor-1" }),
    );
  });

  it("binds a delegated checkout's financial account into its conflict digest", async () => {
    const { service, billing } = harness();
    const checkout = (accountId: string, operationKey: string) =>
      service.createCheckout({
        subjectId: "actor-1",
        accountId,
        offerKey: "pack",
        returnUrl: "https://app.example/return",
        cancelUrl: "https://app.example/cancel",
        operationKey,
      });

    await checkout("account-1", "checkout-account-1");
    await checkout("account-2", "checkout-account-2");

    const [first, second] = billing.createOrGetCheckoutIntent.mock.calls.map(
      ([input]) => input.requestDigest,
    );
    expect(first).not.toBe(second);
  });

  it.each([
    { returnUrl: "https://app.example/another-return" },
    { cancelUrl: "https://app.example/another-cancel" },
    { email: "another@example.com" },
    { metadata: { campaign: "other" } },
  ])("rejects a checkout retry with changed provider parameters: %j", async (changed) => {
    const { service, billing, beta } = harness();
    const checkout = {
      subjectId: "actor-1",
      accountId: "account-1",
      offerKey: "pack",
      returnUrl: "https://app.example/return",
      cancelUrl: "https://app.example/cancel",
      email: "first@example.com",
      metadata: { campaign: "first" },
      operationKey: "same-checkout",
    };
    await service.createCheckout(checkout);
    const request = billing.createOrGetCheckoutIntent.mock.calls[0]![0];
    billing.createOrGetCheckoutIntent.mockResolvedValue(
      intent({
        provider: request.provider,
        requestDigest: request.requestDigest,
      }),
    );
    await expect(service.createCheckout({ ...checkout, ...changed })).rejects.toBeInstanceOf(
      CheckoutConflictError,
    );
    expect(beta.createCheckoutSession).toHaveBeenCalledOnce();
  });

  it("returns the persisted provider session for an exact checkout replay", async () => {
    const beta = provider("beta");
    const { service, billing } = harness({ beta });
    billing.createOrGetCheckoutIntent.mockImplementation(async (value) =>
      intent({
        requestDigest: value.requestDigest,
        provider: value.provider,
        providerSessionId: "session-replay",
        checkoutUrl: "https://checkout.example/replay",
      }),
    );

    await expect(
      service.createCheckout({
        subjectId: "subject-1",
        accountId: "account-1",
        offerKey: "pack",
        returnUrl: "https://app.example/return",
        cancelUrl: "https://app.example/cancel",
        operationKey: "checkout-replay",
      }),
    ).resolves.toMatchObject({
      intentId: "intent-1",
      url: "https://checkout.example/replay",
    });
    expect(beta.createCheckoutSession).not.toHaveBeenCalled();
  });

  it("keeps a checkout replayable when provider-session persistence fails", async () => {
    const beta = provider("beta");
    const { service, billing } = harness({ beta });
    billing.updateCheckoutIntent.mockRejectedValueOnce(new Error("database unavailable"));
    const checkout = {
      subjectId: "subject-1",
      accountId: "account-1",
      offerKey: "pack",
      returnUrl: "https://app.example/return",
      cancelUrl: "https://app.example/cancel",
      operationKey: "checkout-persistence-retry",
    };

    await expect(service.createCheckout(checkout)).rejects.toThrow("database unavailable");
    await expect(service.createCheckout(checkout)).resolves.toMatchObject({
      intentId: "intent-1",
    });
    expect(beta.createCheckoutSession).toHaveBeenCalledTimes(2);
    expect(beta.createCheckoutSession).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({ idempotencyKey: "bursar:checkout:intent-1" }),
    );
    expect(beta.createCheckoutSession).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ idempotencyKey: "bursar:checkout:intent-1" }),
    );
    expect(billing.updateCheckoutIntent).not.toHaveBeenCalledWith("intent-1", {
      status: "failed",
    });
  });

  it("replays with the original customer when its mapping changes after session creation", async () => {
    const { service, billing, beta } = harness();
    billing.updateCheckoutIntent.mockRejectedValueOnce(new Error("database unavailable"));
    const checkout = {
      subjectId: "subject-1",
      accountId: "account-1",
      offerKey: "pack",
      returnUrl: "https://app.example/return",
      cancelUrl: "https://app.example/cancel",
      operationKey: "customer-change",
    };
    await expect(service.createCheckout(checkout)).rejects.toThrow("database unavailable");
    const request = billing.createOrGetCheckoutIntent.mock.calls[0]![0];
    billing.createOrGetCheckoutIntent.mockResolvedValue(
      intent({
        provider: request.provider,
        requestDigest: request.requestDigest,
      }),
    );
    billing.getCustomerByUserId.mockResolvedValue({
      provider: "beta",
      providerCustomerId: "new-customer",
    });
    await expect(service.createCheckout(checkout)).resolves.toMatchObject({
      intentId: "intent-1",
    });
    expect(beta.createCheckoutSession).toHaveBeenCalledTimes(2);
    expect(vi.mocked(beta.createCheckoutSession).mock.calls[0]![0].customerId).toBeUndefined();
    expect(vi.mocked(beta.createCheckoutSession).mock.calls[1]![0].customerId).toBeUndefined();
  });

  it("does not create a provider session for an expired intent without a URL", async () => {
    const { service, billing, beta } = harness();
    billing.createOrGetCheckoutIntent.mockImplementation(async (value) =>
      intent({
        provider: value.provider,
        requestDigest: value.requestDigest,
        expiresAt: "2020-01-01T00:00:00Z",
      }),
    );
    await expect(
      service.createCheckout({
        subjectId: "subject-1",
        accountId: "account-1",
        offerKey: "pack",
        returnUrl: "https://app.example/return",
        cancelUrl: "https://app.example/cancel",
        operationKey: "expired-checkout",
      }),
    ).rejects.toBeInstanceOf(CheckoutConflictError);
    expect(beta.createCheckoutSession).not.toHaveBeenCalled();
    expect(billing.updateCheckoutIntent).toHaveBeenCalledWith("intent-1", {
      status: "expired",
    });
  });

  it("keeps a checkout replayable when customer persistence fails", async () => {
    const beta = provider("beta");
    const { service, billing } = harness({ beta });
    billing.upsertCustomer.mockRejectedValueOnce(new Error("customer database unavailable"));
    const checkout = {
      subjectId: "subject-1",
      accountId: "account-1",
      offerKey: "pack",
      returnUrl: "https://app.example/return",
      cancelUrl: "https://app.example/cancel",
      operationKey: "checkout-customer-retry",
    };

    await expect(service.createCheckout(checkout)).rejects.toThrow("customer database unavailable");
    expect(billing.updateCheckoutIntent).not.toHaveBeenCalled();

    await expect(service.createCheckout(checkout)).resolves.toMatchObject({
      intentId: "intent-1",
    });
    expect(beta.createCheckoutSession).toHaveBeenCalledTimes(2);
    expect(beta.createCheckoutSession).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({ idempotencyKey: "bursar:checkout:intent-1" }),
    );
    expect(beta.createCheckoutSession).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ idempotencyKey: "bursar:checkout:intent-1" }),
    );
    expect(billing.updateCheckoutIntent).toHaveBeenCalledOnce();
  });

  it("resolves only catalog offer keys while enforcing offer type and quantity", async () => {
    const { service } = harness();
    await expect(
      service.createCheckout({
        subjectId: "subject-1",
        accountId: "account-1",
        offerKey: "missing",
        returnUrl: "https://app.example",
        cancelUrl: "https://app.example",
        operationKey: "operation-1",
      }),
    ).rejects.toBeInstanceOf(UnknownOfferError);
    await expect(
      service.createCheckout({
        subjectId: "subject-1",
        accountId: "account-1",
        offerKey: "pack",
        type: "subscription",
        returnUrl: "https://app.example",
        cancelUrl: "https://app.example",
        operationKey: "operation-2",
      }),
    ).rejects.toBeInstanceOf(UnknownOfferError);
    await expect(
      service.createCheckout({
        subjectId: "subject-1",
        accountId: "account-1",
        offerKey: "pack",
        quantity: 6,
        returnUrl: "https://app.example",
        cancelUrl: "https://app.example",
        operationKey: "operation-3",
      }),
    ).rejects.toBeInstanceOf(InvalidOfferQuantityError);
  });

  it("does not replay a terminal checkout URL", async () => {
    const beta = provider("beta");
    beta.getCheckoutSessionStatus = vi.fn(async () => ({
      paymentStatus: "succeeded" as const,
    }));
    const { service, billing } = harness({ beta });
    billing.createOrGetCheckoutIntent.mockImplementation(async (value) =>
      intent({
        requestDigest: value.requestDigest,
        provider: value.provider,
        providerSessionId: "session-1",
        checkoutUrl: "https://checkout.example/old",
      }),
    );

    await expect(
      service.createCheckout({
        subjectId: "subject-1",
        accountId: "account-1",
        offerKey: "pack",
        returnUrl: "https://app.example",
        cancelUrl: "https://app.example",
        operationKey: "operation-1",
      }),
    ).rejects.toBeInstanceOf(CheckoutCompletedError);
    expect(beta.createCheckoutSession).not.toHaveBeenCalled();
    expect(billing.updateCheckoutIntent).toHaveBeenCalledWith("intent-1", {
      status: "completed",
    });
  });

  it("makes subscription lifecycle no-ops without invoking providers", async () => {
    const { service, billing, alphaFactory } = harness();
    billing.getUserSubscription.mockResolvedValue(
      activeSubscription({ status: "canceled", cancelAtPeriodEnd: false }),
    );
    await expect(
      service.cancelSubscription({
        accountId: "user-1",
        operationKey: "cancel-1",
      }),
    ).resolves.toEqual({ ok: true });
    billing.getUserSubscription.mockResolvedValue(activeSubscription());
    await expect(
      service.reactivateSubscription({
        accountId: "user-1",
        operationKey: "reactivate-1",
      }),
    ).resolves.toEqual({ ok: true });
    expect(alphaFactory).not.toHaveBeenCalled();
  });

  it("schedules cancellation for a past-due subscription through its provider", async () => {
    const { service, billing, alpha } = harness();
    billing.getUserSubscription.mockResolvedValue(
      activeSubscription({ status: "past_due", cancelAtPeriodEnd: false }),
    );

    await expect(
      service.cancelSubscription({
        accountId: "user-1",
        operationKey: "cancel-past-due",
      }),
    ).resolves.toEqual({ ok: true, pending: true });

    expect(alpha.cancelSubscription).toHaveBeenCalledWith(
      "subscription-1",
      "cancel-past-due:cancel-subscription:5#alpha:14#subscription-1",
    );
    expect(billing.ingestBillingEvent).toHaveBeenCalledWith(
      expect.objectContaining({
        eventType: "subscription.cancellation_scheduled",
        accountId: "user-1",
        subscription: expect.objectContaining({
          providerSubscriptionId: "subscription-1",
          cancelAtPeriodEnd: true,
        }),
      }),
    );
  });

  it.each([
    ["pro_month", "upgrade", "immediately", "prorated_immediately_keep_cycle"],
    ["peer_month", "lateral", "immediately", "prorated_immediately_keep_cycle"],
    ["basic_year", "cadence_change", "next_billing_date", "do_not_bill"],
  ] as const)(
    "classifies %s as %s from explicit rank and cadence",
    async (offerKey, classification, effectiveAt, prorationBillingMode) => {
      const { service, billing, alpha } = harness();
      billing.getActiveSubscription.mockResolvedValue(activeSubscription());

      const result = await service.previewPlanChange({
        accountId: "user-1",
        offerKey,
      });

      expect(result.classification).toBe(classification);
      if (result.unchanged) throw new Error("Expected a plan-change quote");
      expect(result.preview.currency).toBe("USD");
      expect(alpha.previewChangePlan).toHaveBeenCalledWith(
        expect.objectContaining({ effectiveAt, prorationBillingMode }),
      );
    },
  );

  it("switches distinct offers with the same plan and cadence using lateral policy", async () => {
    const config = catalog();
    Object.assign(config.commerce.offers, {
      basic_month_alt: {
        ...config.commerce.offers.basic_month,
        providers: {
          alpha: {
            type: "custom_object",
            object_kind: "subscription",
            external_id: "alpha-basic-month-alt",
          },
        },
      },
    });
    const { service, billing, alpha } = harness();
    billing.getActiveCatalogDocument.mockResolvedValue(config);
    billing.getActiveSubscription.mockResolvedValue(activeSubscription());
    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "basic_month_alt",
    });
    expect(preview.classification).toBe("lateral");
    if (preview.unchanged) throw new Error("Expected a quote");
    await service.confirmPlanChange({
      accountId: "user-1",
      offerKey: "basic_month_alt",
      operationKey: "switch",
      quoteFingerprint: preview.quoteFingerprint,
    });
    expect(alpha.changePlan).toHaveBeenCalled();
  });

  it("checks availability and requires a known current offer", async () => {
    const config = catalog();
    Object.assign(config.commerce.offers.pro_month, {
      availability: { regions: ["IN"] },
    });
    const { service, billing, alpha } = harness();
    billing.getActiveCatalogDocument.mockResolvedValue(config);
    billing.getActiveSubscription.mockResolvedValue(activeSubscription());
    await expect(
      service.previewPlanChange({ accountId: "user-1", offerKey: "pro_month" }),
    ).rejects.toThrow("availability");
    await expect(
      service.previewPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        region: "US",
      }),
    ).rejects.toThrow("availability");
    await expect(
      service.previewPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        region: "in",
      }),
    ).rejects.toThrow("uppercase ISO");
    expect(alpha.previewChangePlan).not.toHaveBeenCalled();
    await expect(
      service.previewPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        region: "IN",
      }),
    ).resolves.toMatchObject({ classification: "upgrade" });
    vi.mocked(alpha.previewChangePlan!).mockClear();
    Object.assign(config.commerce.offers.pro_month, {
      availability: { starts_at: "2099-01-01T00:00:00Z", regions: [] },
    });
    await expect(
      service.previewPlanChange({ accountId: "user-1", offerKey: "pro_month" }),
    ).rejects.toThrow("availability");
    await expect(
      service.confirmPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        operationKey: "future",
        quoteFingerprint: "x",
      }),
    ).rejects.toThrow("availability");
    Object.assign(config.commerce.offers.pro_month, {
      availability: { ends_at: "2000-01-01T00:00:00Z", regions: [] },
    });
    await expect(
      service.previewPlanChange({ accountId: "user-1", offerKey: "pro_month" }),
    ).rejects.toThrow("availability");
    await expect(
      service.confirmPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        operationKey: "past",
        quoteFingerprint: "x",
      }),
    ).rejects.toThrow("availability");
    expect(alpha.previewChangePlan).not.toHaveBeenCalled();
    expect(alpha.changePlan).not.toHaveBeenCalled();
    Object.assign(config.commerce.offers.pro_month, {
      availability: { regions: ["IN"] },
    });
    billing.getActiveSubscription.mockResolvedValue(activeSubscription({ offerKey: null }));
    await expect(
      service.previewPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        region: "IN",
      }),
    ).rejects.toThrow("Current subscription offer is unknown");
  });

  it("does not misclassify an immediate no-proration change as scheduled", async () => {
    const config = catalog();
    config.commerce.subscription_changes.upgrade.proration = "none";
    const { service, billing, alpha } = harness();
    billing.getActiveCatalogDocument.mockResolvedValue(config);
    billing.getActiveSubscription.mockResolvedValue(activeSubscription());

    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "pro_month",
    });
    if (preview.unchanged) throw new Error("Expected a plan-change quote");
    const result = await service.confirmPlanChange({
      accountId: "user-1",
      offerKey: "pro_month",
      quoteFingerprint: preview.quoteFingerprint,
      operationKey: "immediate-without-proration",
    });

    expect(result.scheduled).toBe(false);
    expect(billing.createBillingSubscriptionChange).toHaveBeenCalledWith(
      expect.objectContaining({
        effective: "immediate",
        prorationBehavior: "none",
      }),
    );
    expect(alpha.changePlan).toHaveBeenCalledWith(
      expect.objectContaining({
        effectiveAt: "immediately",
        prorationBillingMode: "do_not_bill",
      }),
    );
  });

  it.each([
    ["month", "basic_month", "pro_month", "prorated_immediately_keep_cycle"],
    ["year", "basic_year", "pro_month", "prorated_immediately"],
    ["month", "basic_month", "basic_year", "prorated_immediately_keep_cycle"],
  ] as const)(
    "uses the same proration for %s to %s preview and change",
    async (interval, currentOffer, targetOffer, mode) => {
      const config = catalog();
      Object.assign(config.commerce.subscription_changes.cadence_change, {
        effective: "immediate",
        proration: "prorated",
      });
      const { service, billing, alpha } = harness();
      billing.getActiveCatalogDocument.mockResolvedValue(config);
      billing.getActiveSubscription.mockResolvedValue(
        activeSubscription({ interval, offerKey: currentOffer }),
      );
      const preview = await service.previewPlanChange({
        accountId: "user-1",
        offerKey: targetOffer,
      });
      if (preview.unchanged) throw new Error("Expected a plan-change quote");
      await service.confirmPlanChange({
        accountId: "user-1",
        offerKey: targetOffer,
        quoteFingerprint: preview.quoteFingerprint,
        operationKey: `mode-${interval}-${targetOffer}`,
      });
      expect(alpha.previewChangePlan).toHaveBeenLastCalledWith(
        expect.objectContaining({ effectiveAt: "immediately", prorationBillingMode: mode }),
      );
      expect(alpha.changePlan).toHaveBeenCalledWith(
        expect.objectContaining({ effectiveAt: "immediately", prorationBillingMode: mode }),
      );
    },
  );

  it("refreshes a quote and rejects financially changed confirmation", async () => {
    const alpha = provider("alpha");
    vi.mocked(alpha.previewChangePlan!)
      .mockResolvedValueOnce({
        totalAmount: 100,
        settlementAmount: 100,
        currency: "USD",
        lineItems: [],
        effectiveAt: "2026-08-01T00:00:00.000Z",
      })
      .mockResolvedValueOnce({
        totalAmount: 125,
        settlementAmount: 125,
        currency: "USD",
        lineItems: [],
        effectiveAt: "2026-08-01T00:00:00.000Z",
      });
    const { service, billing } = harness({ alpha });
    billing.getActiveSubscription.mockResolvedValue(activeSubscription());
    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "pro_month",
    });
    if (preview.unchanged) throw new Error("Expected a plan-change quote");

    await expect(
      service.confirmPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        quoteFingerprint: preview.quoteFingerprint,
        operationKey: "change-1",
      }),
    ).rejects.toBeInstanceOf(QuoteChangedError);
    expect(billing.createBillingSubscriptionChange).not.toHaveBeenCalled();
    expect(alpha.changePlan).not.toHaveBeenCalled();
  });

  it("rejects confirmation when a refreshed scheduled date changes", async () => {
    const alpha = provider("alpha");
    vi.mocked(alpha.previewChangePlan!)
      .mockResolvedValueOnce({
        totalAmount: 0,
        settlementAmount: 0,
        currency: "USD",
        lineItems: [],
        effectiveAt: "2026-09-01T00:00:00.000Z",
        nextBillingDate: "2026-09-01T00:00:00.000Z",
      })
      .mockResolvedValueOnce({
        totalAmount: 0,
        settlementAmount: 0,
        currency: "USD",
        lineItems: [],
        effectiveAt: "2026-10-01T00:00:00.000Z",
        nextBillingDate: "2026-10-01T00:00:00.000Z",
      });
    const { service, billing } = harness({ alpha });
    billing.getActiveSubscription.mockResolvedValue(activeSubscription());
    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "basic_year",
    });
    if (preview.unchanged) throw new Error("Expected a plan-change quote");

    await expect(
      service.confirmPlanChange({
        accountId: "user-1",
        offerKey: "basic_year",
        quoteFingerprint: preview.quoteFingerprint,
        operationKey: "scheduled-change-1",
      }),
    ).rejects.toBeInstanceOf(QuoteChangedError);
    expect(billing.createBillingSubscriptionChange).not.toHaveBeenCalled();
    expect(alpha.changePlan).not.toHaveBeenCalled();
  });

  it("accepts a refreshed immediate execution timestamp", async () => {
    const alpha = provider("alpha");
    vi.mocked(alpha.previewChangePlan!)
      .mockResolvedValueOnce({
        totalAmount: 100,
        settlementAmount: 100,
        currency: "USD",
        lineItems: [],
        effectiveAt: "2026-08-01T00:00:00.000Z",
        nextBillingDate: "2026-09-01T00:00:00.000Z",
      })
      .mockResolvedValueOnce({
        totalAmount: 100,
        settlementAmount: 100,
        currency: "USD",
        lineItems: [],
        effectiveAt: "2026-08-01T00:00:05.000Z",
        nextBillingDate: "2026-09-01T00:00:00.000Z",
      });
    const { service, billing } = harness({ alpha });
    billing.getActiveSubscription.mockResolvedValue(activeSubscription());
    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "pro_month",
    });
    if (preview.unchanged) throw new Error("Expected a plan-change quote");

    await expect(
      service.confirmPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        quoteFingerprint: preview.quoteFingerprint,
        operationKey: "immediate-change-1",
      }),
    ).resolves.toMatchObject({
      success: true,
      scheduled: false,
      effectiveAt: "2026-08-01T00:00:05.000Z",
    });
    expect(billing.createBillingSubscriptionChange).toHaveBeenCalledWith(
      expect.objectContaining({ effectiveAt: "2026-08-01T00:00:05.000Z" }),
    );
    expect(alpha.changePlan).toHaveBeenCalledOnce();
  });

  it("rejects non-finite provider plan-change quotes", async () => {
    const alpha = provider("alpha");
    vi.mocked(alpha.previewChangePlan!).mockResolvedValue({
      totalAmount: Number.NaN,
      settlementAmount: 100,
      currency: "USD",
      lineItems: [],
      effectiveAt: "2026-08-01T00:00:00.000Z",
    });
    const { service, billing } = harness({ alpha });
    billing.getActiveSubscription.mockResolvedValue(activeSubscription());

    await expect(
      service.previewPlanChange({ accountId: "user-1", offerKey: "pro_month" }),
    ).rejects.toMatchObject({
      name: "ProviderResponseError",
      provider: "alpha",
      operation: "previewChangePlan",
    });
  });

  it("requires explicit cancellation before replacing a scheduled plan change", async () => {
    const alpha = provider("alpha");
    const { service, billing } = harness({ alpha });
    billing.getActiveSubscription.mockResolvedValue(activeSubscription());
    const existing: BillingSubscriptionChange = {
      id: "old-change",
      subscriptionId: "subscription-row",
      fromOfferId: "offer-basic",
      toOfferId: "offer-pro",
      fromOffer: {
        offerId: "offer-basic",
        offerKey: "basic_month",
        planId: "plan-basic",
        plan: "basic",
        interval: "month",
        intervalCount: 1,
      },
      toOffer: {
        offerId: "offer-pro",
        offerKey: "pro_month",
        planId: "plan-pro",
        plan: "pro",
        interval: "month",
        intervalCount: 1,
      },
      effectiveAt: "2026-09-01T00:00:00.000Z",
      effective: "renewal" as const,
      state: "scheduled" as const,
      prorationBehavior: "none" as const,
      idempotencyKey: "old-operation",
    };
    billing.getOpenBillingSubscriptionChange.mockResolvedValue(existing);
    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "pro_month",
    });
    if (preview.unchanged) throw new Error("Expected a plan-change quote");

    await expect(
      service.confirmPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        quoteFingerprint: preview.quoteFingerprint,
        operationKey: "new-operation",
      }),
    ).rejects.toThrow(CheckoutConflictError);

    expect(alpha.cancelScheduledPlanChange).not.toHaveBeenCalled();
    expect(billing.createBillingSubscriptionChange).not.toHaveBeenCalled();
    expect(alpha.changePlan).not.toHaveBeenCalled();
  });

  it("scopes provider plan-change keys to the durable change across subscriptions and retries", async () => {
    const alpha = provider("alpha");
    const seen = new Map<string, string>();
    const record = (key: string, request: string) => {
      const previous = seen.get(key);
      if (previous && previous !== request) throw new Error("provider idempotency conflict");
      seen.set(key, request);
    };
    vi.mocked(alpha.reactivateSubscription!).mockImplementation(async (subscriptionId, key) => {
      record(key!, `reactivate:${subscriptionId}`);
    });
    vi.mocked(alpha.changePlan!).mockImplementation(async (params) => {
      record(params.idempotencyKey!, `change:${params.providerSubscriptionId}`);
      return { providerOperationId: "provider-change" };
    });
    vi.mocked(alpha.cancelSubscription!).mockImplementation(async (subscriptionId, key) => {
      record(key!, `restore:${subscriptionId}`);
    });
    const { service, billing } = harness({ alpha });
    billing.getActiveSubscription.mockImplementation(async (accountId) =>
      activeSubscription({
        providerSubscriptionId: `subscription-${accountId}`,
        cancelAtPeriodEnd: true,
      }),
    );
    const create = billing.createBillingSubscriptionChange.getMockImplementation()!;
    billing.createBillingSubscriptionChange.mockImplementation(async (input) => ({
      ...(await create(input)),
      id: `change-${input.providerSubscriptionId}`,
    }));
    for (const accountId of ["one", "two", "one"]) {
      const preview = await service.previewPlanChange({
        accountId,
        offerKey: "pro_month",
      });
      if (preview.unchanged) throw new Error("Expected a plan-change quote");
      await service.confirmPlanChange({
        accountId,
        offerKey: "pro_month",
        operationKey: "upgrade-1",
        quoteFingerprint: preview.quoteFingerprint,
      });
    }
    expect(seen.size).toBe(4);
    expect(alpha.changePlan).toHaveBeenCalledTimes(3);
    const keys = vi.mocked(alpha.changePlan!).mock.calls.map(([params]) => params.idempotencyKey);
    expect(keys[0]).toBe(keys[2]);
    expect(keys[0]).not.toBe(keys[1]);
    vi.mocked(alpha.changePlan!).mockRejectedValue(
      Object.assign(new Error("declined"), { statusCode: 402 }),
    );
    for (const accountId of ["one", "two"]) {
      const preview = await service.previewPlanChange({
        accountId,
        offerKey: "pro_month",
      });
      if (preview.unchanged) throw new Error("Expected a plan-change quote");
      await expect(
        service.confirmPlanChange({
          accountId,
          offerKey: "pro_month",
          operationKey: "upgrade-1",
          quoteFingerprint: preview.quoteFingerprint,
        }),
      ).rejects.toThrow("declined");
    }
    expect(alpha.cancelSubscription).toHaveBeenCalledTimes(2);
    expect(seen.size).toBe(6);
  });

  it("restores a scheduled cancellation when a provider plan change fails", async () => {
    const alpha = provider("alpha");
    vi.mocked(alpha.changePlan!).mockRejectedValue(
      Object.assign(new Error("change failed"), { statusCode: 402 }),
    );
    const { service, billing } = harness({ alpha });
    billing.getActiveSubscription.mockResolvedValue(
      activeSubscription({ cancelAtPeriodEnd: true }),
    );
    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "pro_month",
    });
    if (preview.unchanged) throw new Error("Expected a plan-change quote");

    await expect(
      service.confirmPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        quoteFingerprint: preview.quoteFingerprint,
        operationKey: "change-fails",
      }),
    ).rejects.toThrow("change failed");

    expect(alpha.reactivateSubscription).toHaveBeenCalledWith(
      "subscription-1",
      "change-row:plan-change:5#alpha:14#subscription-1:keep",
    );
    expect(alpha.cancelSubscription).toHaveBeenCalledWith(
      "subscription-1",
      "change-row:plan-change:5#alpha:14#subscription-1:restore-cancellation",
    );
    expect(billing.updateBillingSubscriptionChange).toHaveBeenLastCalledWith(expect.any(String), {
      state: "failed",
      errorMessage: "subscription_change_failed:Error",
    });
  });

  it("retains an uncertain provider schedule for cancellation and reports it as unconfirmed", async () => {
    const alpha = provider("alpha");
    vi.mocked(alpha.changePlan!).mockRejectedValue(
      new ProviderOperationOutcomeUnknownError("schedule-1", new Error("timeout")),
    );
    const { service, billing } = harness({ alpha });
    const config = catalog();
    config.commerce.subscription_changes.upgrade.effective = "renewal";
    billing.getActiveCatalogDocument.mockResolvedValue(config);
    billing.getActiveSubscription.mockResolvedValue(activeSubscription());
    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "pro_month",
    });
    if (preview.unchanged) throw new Error("Expected a plan-change quote");
    const input = {
      accountId: "user-1",
      offerKey: "pro_month",
      operationKey: "schedule-unknown",
      quoteFingerprint: preview.quoteFingerprint,
    };
    await expect(service.confirmPlanChange(input)).rejects.toBeInstanceOf(
      ProviderOperationOutcomeUnknownError,
    );
    expect(billing.updateBillingSubscriptionChange).toHaveBeenCalledWith("change-row", {
      state: "scheduled",
      providerOperationId: "schedule-1",
      errorMessage: "provider_outcome_unknown",
    });
    const created = await billing.createBillingSubscriptionChange.mock.results[0]!.value;
    billing.getOpenBillingSubscriptionChange.mockResolvedValue({
      ...created,
      state: "scheduled",
      providerOperationId: "schedule-1",
      errorMessage: "provider_outcome_unknown",
    });
    await expect(service.confirmPlanChange(input)).resolves.toMatchObject({
      pending: true,
      scheduled: false,
      providerOutcomeUnknown: true,
    });
    await service.cancelScheduledPlanChange({
      accountId: "user-1",
      operationKey: "cancel",
    });
    expect(alpha.cancelScheduledPlanChange).toHaveBeenCalledWith(
      "subscription-1",
      "schedule-1",
      expect.any(String),
    );
  });

  it("leaves the change open if restoring cancellation fails", async () => {
    const alpha = provider("alpha");
    vi.mocked(alpha.changePlan!).mockRejectedValue(
      Object.assign(new Error("declined"), { statusCode: 402 }),
    );
    vi.mocked(alpha.cancelSubscription!).mockRejectedValue(new Error("restoration timed out"));
    const { service, billing } = harness({ alpha });
    billing.getActiveSubscription.mockResolvedValue(
      activeSubscription({ cancelAtPeriodEnd: true }),
    );
    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "pro_month",
    });
    if (preview.unchanged) throw new Error("Expected a plan-change quote");
    await expect(
      service.confirmPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        quoteFingerprint: preview.quoteFingerprint,
        operationKey: "restore-timeout",
      }),
    ).rejects.toThrow("original subscription cancellation could not be restored");
    expect(alpha.cancelSubscription).toHaveBeenCalledOnce();
    expect(billing.updateBillingSubscriptionChange).toHaveBeenCalledWith("change-row", {
      state: "awaiting_payment",
      errorMessage: "provider_outcome_unknown",
    });
  });

  it("does not resubmit or restore cancellation after an ambiguous provider timeout", async () => {
    const alpha = provider("alpha");
    let providerAccepted = false;
    vi.mocked(alpha.changePlan!).mockImplementation(async () => {
      providerAccepted = true;
      throw new Error("connection lost after request");
    });
    const { service, billing } = harness({ alpha });
    billing.getActiveSubscription.mockResolvedValue(
      activeSubscription({ cancelAtPeriodEnd: true }),
    );
    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "pro_month",
    });
    if (preview.unchanged) throw new Error("Expected a plan-change quote");
    const input = {
      accountId: "user-1",
      offerKey: "pro_month",
      quoteFingerprint: preview.quoteFingerprint,
      operationKey: "timeout-change",
    };
    await expect(service.confirmPlanChange(input)).rejects.toThrow("connection lost");
    expect(providerAccepted).toBe(true);
    expect(alpha.cancelSubscription).not.toHaveBeenCalled();
    expect(billing.updateBillingSubscriptionChange).toHaveBeenCalledWith("change-row", {
      state: "awaiting_payment",
      errorMessage: "provider_outcome_unknown",
    });
    const created = await billing.createBillingSubscriptionChange.mock.results[0]!.value;
    billing.getOpenBillingSubscriptionChange.mockResolvedValue({
      ...created,
      errorMessage: "provider_outcome_unknown",
      idempotencyKey: input.operationKey,
    });
    await expect(service.confirmPlanChange(input)).resolves.toMatchObject({
      success: true,
      pending: true,
    });
    expect(alpha.changePlan).toHaveBeenCalledOnce();
  });

  it("keeps a provider-accepted plan change open if recording its operation fails", async () => {
    const alpha = provider("alpha");
    const { service, billing } = harness({ alpha });
    billing.getActiveSubscription.mockResolvedValue(
      activeSubscription({ cancelAtPeriodEnd: true }),
    );
    billing.updateBillingSubscriptionChange.mockRejectedValue(new Error("database unavailable"));
    const preview = await service.previewPlanChange({
      accountId: "user-1",
      offerKey: "pro_month",
    });
    if (preview.unchanged) throw new Error("Expected a plan-change quote");

    await expect(
      service.confirmPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        quoteFingerprint: preview.quoteFingerprint,
        operationKey: "change-record-fails",
      }),
    ).rejects.toThrow("database unavailable");
    expect(alpha.changePlan).toHaveBeenCalledOnce();
    expect(alpha.cancelSubscription).not.toHaveBeenCalled();
    expect(billing.updateBillingSubscriptionChange).toHaveBeenCalledOnce();
    expect(billing.updateBillingSubscriptionChange).toHaveBeenCalledWith(expect.any(String), {
      providerOperationId: "change-1",
      state: "awaiting_payment",
    });
    const created = await billing.createBillingSubscriptionChange.mock.results[0]!.value;
    billing.getOpenBillingSubscriptionChange.mockResolvedValue(created);
    await expect(
      service.confirmPlanChange({
        accountId: "user-1",
        offerKey: "pro_month",
        quoteFingerprint: preview.quoteFingerprint,
        operationKey: "change-record-fails",
      }),
    ).resolves.toMatchObject({ success: true, pending: true });
    expect(alpha.changePlan).toHaveBeenCalledOnce();
  });

  it("reports optional portal capabilities with a typed error", async () => {
    const alpha = provider("alpha");
    delete alpha.createCustomerPortalSession;
    const { service, billing } = harness({ alpha });
    billing.getCustomerByUserId.mockResolvedValue({
      provider: "alpha",
      providerCustomerId: "customer-1",
    });

    await expect(
      service.createPortalSession({
        accountId: "user-1",
        returnUrl: "https://app.example/billing",
      }),
    ).rejects.toBeInstanceOf(ProviderCapabilityNotSupportedError);
  });

  it("scopes subscription portal links to the account's subscription and customer", async () => {
    const alpha = provider("alpha");
    alpha.createSubscriptionPortalSession = vi.fn(async () => ({
      url: "https://portal.example/subscription",
    }));
    const { service, billing } = harness({ alpha });
    billing.getUserSubscription.mockResolvedValue(activeSubscription());
    billing.getCustomerByUserId.mockResolvedValue({
      provider: "alpha",
      providerCustomerId: "customer-1",
    });
    const input = {
      accountId: "user-1",
      purpose: "subscription" as const,
      returnUrl: "https://app.example/billing",
    };
    await expect(service.createPortalSession(input)).resolves.toEqual({
      url: "https://portal.example/subscription",
    });
    expect(billing.getUserSubscription).toHaveBeenCalledWith("user-1");
    expect(billing.getCustomerByUserId).toHaveBeenCalledWith("user-1", "alpha");
    expect(alpha.createSubscriptionPortalSession).toHaveBeenCalledWith({
      customerId: "customer-1",
      subscriptionId: activeSubscription().providerSubscriptionId,
      returnUrl: input.returnUrl,
    });
    delete alpha.createSubscriptionPortalSession;
    await expect(service.createPortalSession(input)).rejects.toBeInstanceOf(
      ProviderCapabilityNotSupportedError,
    );
    billing.getCustomerByUserId.mockResolvedValue({
      provider: "beta",
      providerCustomerId: "customer-2",
    });
    await expect(service.createPortalSession(input)).rejects.toMatchObject({
      name: "CommerceResourceNotFoundError",
    });
    billing.getUserSubscription.mockResolvedValue(null);
    await expect(service.createPortalSession(input)).rejects.toMatchObject({
      name: "CommerceResourceNotFoundError",
    });
  });

  it("returns document references and section-level availability for optional failures", async () => {
    const { service, billing, credits } = harness();
    billing.listBillingInvoices.mockResolvedValue({
      items: [
        {
          provider: "alpha",
          providerInvoiceId: "invoice-1",
          status: "paid",
          amountPaidMinor: 1000,
          amountDueMinor: 1000,
          currency: "USD",
        },
      ],
      nextCursor: null,
    });
    credits.listLedgerEntries.mockRejectedValue(new Error("history unavailable"));
    credits.listUsageCharges.mockRejectedValue(new Error("usage unavailable"));

    const overview = await service.getAccountOverview("user-1");

    expect(overview.credits.effectiveSpendableBalance.toString()).toBe("35");
    expect(overview.credits.spendOrder).toEqual([
      { type: "bucket", key: "general", label: "General", priority: 10 },
      {
        type: "allowance",
        key: "allowance",
        label: "Plan allowance",
        priority: 20,
      },
    ]);
    expect(credits.listUsageCharges).toHaveBeenCalledWith("user-1", {
      limit: 100,
      includeRecordOnly: false,
    });
    expect(overview.documents).toContainEqual(
      expect.objectContaining({
        kind: "provider_invoice",
        provider: "alpha",
        providerDocumentId: "invoice-1",
      }),
    );
    expect(overview.availability).toMatchObject({
      documents: false,
      providerInvoices: true,
      transactions: false,
      usage: false,
    });
  });

  it("treats a missing allowance window as zero current allowance", async () => {
    const { service, credits } = harness();
    credits.checkAllowance.mockResolvedValue(null);

    const overview = await service.getAccountOverview("user-1");

    expect(overview.credits.effectiveSpendableBalance.toString()).toBe("30");
    expect(overview.credits.allowance).toMatchObject({
      remaining: new Decimal(0),
      periodStart: null,
      periodEnd: null,
    });
  });

  it("treats core credit-state failure as fatal", async () => {
    const { service, credits } = harness();
    credits.getBalance.mockRejectedValue(new Error("ledger unavailable"));
    await expect(service.getAccountOverview("user-1")).rejects.toBeInstanceOf(
      CoreBillingDataUnavailableError,
    );
  });

  it("verifies document ownership before resolving a provider link", async () => {
    const { service, billing, alpha } = harness();
    billing.hasBillingInvoice.mockResolvedValue(true);

    await expect(
      service.getInvoiceLink({
        accountId: "user-1",
        document: {
          kind: "provider_invoice",
          provider: "alpha",
          providerDocumentId: "invoice-1",
        },
      }),
    ).resolves.toEqual({ url: "https://invoice.example/document" });
    expect(alpha.getInvoiceUrl).toHaveBeenCalledWith({
      providerInvoiceId: "invoice-1",
      providerPaymentId: null,
    });
    expect(billing.hasBillingInvoice).toHaveBeenCalledWith("user-1", "alpha", "invoice-1");
    expect(billing.listBillingInvoices).not.toHaveBeenCalled();
    billing.hasBillingInvoice.mockResolvedValue(false);
    await expect(
      service.getInvoiceLink({
        accountId: "user-2",
        document: {
          kind: "provider_invoice",
          provider: "alpha",
          providerDocumentId: "invoice-1",
        },
      }),
    ).rejects.toThrow("Invoice not found");
    expect(alpha.getInvoiceUrl).toHaveBeenCalledOnce();
  });

  it("requires an owned billing record for a ledger document", async () => {
    const { service, credits, billing, alpha } = harness();
    credits.getLedgerEntry.mockResolvedValue({
      entryId: "entry",
      accountId: "user-1",
      actorUserId: null,
      operation: "purchase",
      referenceEntryId: null,
      idempotencyKey: null,
      metadata: {
        provider: "alpha",
        provider_document_id: "document",
        provider_payment_id: "payment",
      },
      createdAt: "2026-01-01T00:00:00Z",
      entryType: "purchase",
      amount: new Decimal(5),
    });
    const input = {
      accountId: "user-1",
      document: { kind: "ledger_entry" as const, ledgerEntryId: "entry" },
    };
    await expect(service.getInvoiceLink(input)).rejects.toThrow("Invoice not found");
    expect(alpha.getInvoiceUrl).not.toHaveBeenCalled();
    expect(billing.getOwnedBillingPaymentDocument).toHaveBeenCalledWith(
      "user-1",
      "alpha",
      "payment",
      "document",
    );
    billing.getOwnedBillingPaymentDocument.mockResolvedValue({
      providerPaymentId: "payment",
      providerInvoiceId: "document",
    });
    await expect(service.getInvoiceLink(input)).resolves.toEqual({
      url: "https://invoice.example/document",
    });
    expect(alpha.getInvoiceUrl).toHaveBeenCalledWith({
      providerInvoiceId: "document",
      providerPaymentId: "payment",
    });
  });

  it("checks the account, provider, payment and document identity against persisted payments", async () => {
    const payment = {
      userId: "owner",
      provider: "stripe",
      providerPaymentId: "pay",
      providerInvoiceId: "inv",
    };
    const store = testPaymentStore({
      getBillingPayment: vi.fn().mockResolvedValue(payment),
    });
    const billing = new BillingService(store);
    await expect(
      billing.getOwnedBillingPaymentDocument("owner", "stripe", "pay", "inv"),
    ).resolves.toEqual({ providerPaymentId: "pay", providerInvoiceId: "inv" });
    await expect(
      billing.getOwnedBillingPaymentDocument("other", "stripe", "pay", "inv"),
    ).resolves.toBeNull();
    await expect(
      billing.getOwnedBillingPaymentDocument("owner", "other", "pay", "inv"),
    ).resolves.toBeNull();
    await expect(
      billing.getOwnedBillingPaymentDocument("owner", "stripe", "other", "inv"),
    ).resolves.toBeNull();
    await expect(
      billing.getOwnedBillingPaymentDocument("owner", "stripe", "pay", "other"),
    ).resolves.toBeNull();
  });

  it("requires a persisted invoice link even when Dodo external IDs collide", async () => {
    interface PaymentLinkFixture {
      userId: string;
      provider: string;
      providerPaymentId: string;
      providerInvoiceId: string | null;
    }
    const record: PaymentLinkFixture = {
      userId: "owner",
      provider: "dodo",
      providerPaymentId: "same-id",
      providerInvoiceId: null,
    };
    const store = testPaymentStore({
      getBillingPayment: vi.fn().mockResolvedValue(record),
    });
    const billing = new BillingService(store);
    const lookup = (user: string, provider: string, invoice: string) =>
      billing.getOwnedBillingPaymentDocument(user, provider, "same-id", invoice, {
        requireInvoiceLink: true,
      });
    await expect(lookup("owner", "dodo", "same-id")).resolves.toBeNull();
    record.providerInvoiceId = "other-invoice";
    await expect(lookup("owner", "dodo", "same-id")).resolves.toBeNull();
    record.providerInvoiceId = "same-id";
    await expect(lookup("other-user", "dodo", "same-id")).resolves.toBeNull();
    await expect(lookup("owner", "stripe", "same-id")).resolves.toBeNull();
    await expect(lookup("owner", "dodo", "other-invoice")).resolves.toBeNull();
    await expect(lookup("owner", "dodo", "same-id")).resolves.toEqual({
      providerPaymentId: "same-id",
      providerInvoiceId: "same-id",
    });
  });

  it.each(["stripe", "dodo"] as const)(
    "resolves an owned %s payment through its provider-specific document ID",
    async (name) => {
      const adapter = provider(name);
      adapter.getInvoiceUrl = vi.fn(async (document) =>
        (name === "stripe" ? document.providerInvoiceId : document.providerPaymentId)
          ? { url: "https://invoice.example/document" }
          : null,
      );
      const { service, credits, billing } = harness({
        options: { providers: { [name]: async () => adapter } },
      });
      credits.getLedgerEntry.mockResolvedValue({
        entryId: "entry",
        accountId: "user-1",
        actorUserId: null,
        operation: "purchase",
        referenceEntryId: null,
        idempotencyKey: null,
        metadata: {
          provider: name,
          provider_document_id: "pay",
          provider_payment_id: "pay",
        },
        createdAt: "2026-01-01T00:00:00Z",
        entryType: "purchase",
        amount: new Decimal(5),
      });
      billing.getOwnedBillingPaymentDocument.mockResolvedValue({
        providerPaymentId: "pay",
        providerInvoiceId: "inv",
      });
      await service.getInvoiceLink({
        accountId: "user-1",
        document: { kind: "ledger_entry", ledgerEntryId: "entry" },
      });
      expect(adapter.getInvoiceUrl).toHaveBeenCalledWith({
        providerInvoiceId: "inv",
        providerPaymentId: "pay",
      });
      if (name === "stripe") {
        billing.getOwnedBillingPaymentDocument.mockResolvedValue({
          providerPaymentId: "pay",
          providerInvoiceId: null,
        });
        await expect(
          service.getInvoiceLink({
            accountId: "user-1",
            document: { kind: "ledger_entry", ledgerEntryId: "entry" },
          }),
        ).rejects.toThrow(/No invoice URL is available/);
      }
    },
  );

  it("requires the stored payment-to-invoice link for Dodo ledger invoices", async () => {
    const adapter = provider("dodo");
    adapter.getInvoiceUrl = vi.fn(async ({ providerPaymentId }) =>
      providerPaymentId ? { url: "https://invoice.example/document" } : null,
    );
    const { service, credits, billing } = harness({
      options: { providers: { dodo: async () => adapter } },
    });
    credits.getLedgerEntry.mockResolvedValue({
      entryId: "entry",
      accountId: "user-1",
      actorUserId: null,
      operation: "purchase",
      referenceEntryId: null,
      idempotencyKey: null,
      metadata: {
        provider: "dodo",
        provider_document_id: "invoice",
        provider_payment_id: "payment",
      },
      createdAt: "2026-01-01T00:00:00Z",
      entryType: "purchase",
      amount: new Decimal(5),
    });
    billing.hasBillingInvoice.mockResolvedValue(true);
    billing.getOwnedBillingPaymentDocument.mockResolvedValue(null);
    const input = {
      accountId: "user-1",
      document: { kind: "ledger_entry" as const, ledgerEntryId: "entry" },
    };
    await expect(service.getInvoiceLink(input)).rejects.toThrow(/No invoice URL is available/);
    expect(billing.getOwnedBillingPaymentDocument).toHaveBeenCalledWith(
      "user-1",
      "dodo",
      "payment",
      "invoice",
      { requireInvoiceLink: true },
    );
    billing.getOwnedBillingPaymentDocument.mockResolvedValue({
      providerPaymentId: "payment",
      providerInvoiceId: "invoice",
    });
    await expect(service.getInvoiceLink(input)).resolves.toEqual({
      url: "https://invoice.example/document",
    });
    expect(adapter.getInvoiceUrl).toHaveBeenLastCalledWith({
      providerInvoiceId: "invoice",
      providerPaymentId: "payment",
    });
  });

  it("requires an owned payment for a Dodo direct invoice reference", async () => {
    const adapter = provider("dodo");
    adapter.getInvoiceUrl = vi.fn(async (document) =>
      document.providerPaymentId ? { url: "https://invoice.example/document" } : null,
    );
    const { service, billing } = harness({
      options: { providers: { dodo: async () => adapter } },
    });
    billing.hasBillingInvoice.mockResolvedValue(true);
    const input = {
      accountId: "user-1",
      document: {
        kind: "provider_invoice" as const,
        provider: "dodo",
        providerDocumentId: "pay",
      },
    };
    await expect(service.getInvoiceLink(input)).rejects.toThrow(/No invoice URL is available/);
    billing.getOwnedBillingPaymentDocument.mockResolvedValue({
      providerPaymentId: "pay",
      providerInvoiceId: "pay",
    });
    await expect(service.getInvoiceLink(input)).resolves.toEqual({
      url: "https://invoice.example/document",
    });
    expect(billing.getOwnedBillingPaymentDocument).toHaveBeenCalledWith(
      "user-1",
      "dodo",
      "pay",
      "pay",
      { requireInvoiceLink: true },
    );
    expect(adapter.getInvoiceUrl).toHaveBeenLastCalledWith({
      providerInvoiceId: "pay",
      providerPaymentId: "pay",
    });
  });

  it("uses the persisted auto-recharge provider and avoids provider work when disabled", async () => {
    const { service, billing, alphaFactory } = harness();
    billing.autoRechargeDecision.mockResolvedValue("disabled");
    await expect(service.autoRecharge.processIfNeeded({ accountId: "user-1" })).resolves.toEqual({
      outcome: "disabled",
    });
    expect(alphaFactory).not.toHaveBeenCalled();

    billing.autoRechargeDecision.mockResolvedValue("due");
    billing.getAutoRechargeStatus.mockResolvedValue({
      enabled: true,
      state: "active",
      decision: "due",
      provider: "alpha",
      providerProductId: "price",
      topupKey: "topup",
      quantity: 1,
      thresholdCredits: new Decimal(10),
      maxRecharges: 2,
      windowStart: "2026-01-01T00:00:00Z",
      windowEnd: "2026-02-01T00:00:00Z",
      rechargesInWindow: 0,
      suspendedReason: null,
      pendingAttemptId: null,
    });
    await service.autoRecharge.processIfNeeded({ accountId: "user-1" });
    expect(alphaFactory).toHaveBeenCalledOnce();
    expect(billing.autoRecharge.processIfNeeded).toHaveBeenCalledWith(
      expect.objectContaining({
        userId: "user-1",
        provider: expect.objectContaining({ provider: "alpha" }),
      }),
    );
  });
});
